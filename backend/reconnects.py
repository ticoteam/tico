"""A bot's work on a task stops because an account or a credential needs a person: one card in the task's thread.

The card says what broke in one line ("Sales Bot can't reach Google (ana@acme.example).") and carries the fix: the
person's own Connect Google, the computer's sign-in pop-up, or a credential card. The card is a Paused cause of the
task (`pending`, `hold`: what is missing and who fixes it), which the engine reads; the task's status is never
touched, and no news spends turns on it meanwhile (wake_rules.parked). When the account works again the card says
"Reconnected" and the task's owner gets ONE wake on that task, through the one wake path (H._wake, refs
`reconnected`, an AWAITED kind in backend/wake_rules.py).

One row per task and connection key (`task_reconnects`), so a second failure on the same task reuses its card and
several tasks can wait on one key; Needs you folds them into one item (views.fold_reconnects). A card is live while
its task is unfinished, still has the owner it was opened for, and the card's bot is not archived; a card that stops
being live is retired (its task ended or moved on, `moved`, `bot_gone`) and asks nothing. The wake waits until no
other card stands on the task: a fix while another card stands is owed, and the last card to be fixed delivers every
owed line in one wake (`deliver`, or folded into the next wake H._wake sends it). The keys:

- `google:<account>`: the connector's Google sign-in for that mailbox was refused (backend/connectors.py health).
  Each refusing service (mail, calendar) is kept per account in `google_signin_refusals`, apart from the shared
  service_health row a snapshot or sync overwrites; the card is fixed once every service that refused reports that
  account good again, or the person connects it again (backend/google_connect.py). The person is the mailbox's
  own: only they connect it.
- `login:<computer>:<runtime>:<profile>`: the provider refused that profile's sign-in or key on the computer
  (`auth_rejected` on a run, backend/execution.py; `_default` is the computer's own login, named apart from every
  profile); fixed when that computer reports that profile's login ready, or a run on that profile completes. A
  runtime-wide ready says nothing of a named profile, nor one profile's of another's.
- `verify:<computer>:<runtime>:<profile>`: the provider wants a person to verify the account that login signs in with
  (Antigravity's VALIDATION_REQUIRED, runner-rs hosts/antigravity.rs `verification`); the card carries the provider's
  link. The computer still reports that login signed in, so no heartbeat fixes it: a run on that login that completes
  does, a fallback's included. Until then the task's turn waits for a person to write on it (`verify_waits`,
  execution.job_refusal). `verify:subscription:<id>`: the same for a company subscription the turn was handed, for its
  owner; a turn on that subscription that completes fixes it. An eligible spare of the same runtime bypasses
  the subscription's wait.
- `secret:<bot>:<ENV>`: a credential the task's bot asked for (Agent Ops may ask for another bot's: the card's `bot` is the
  one it is for, the task's `owner` is Agent Ops) (backend/credential_cards.py); fixed when that variable is stored for
  or granted to that bot (backend/credentials.py). Canceling its credential card ends the wait with a wake that
  says so (`dropped`).
- `tool:<id>`: a tool's key was rejected; the Tools page's owner's Reconnect task waits on its key card
  (backend/reconnect_tasks.py), which ends that task with the fix (`settle`) instead of waking it.

Anything else (GitHub, an MCP server's OAuth) is a new key with its own fix kind, opened and fixed through the same
`open` and `fixed`. The person is the bot's operator, else the company owner (usage_limits.recipients), except a
Google mailbox's own person.

This module imports nothing from hubdb at load, so hubdb can import it.
"""

import json

from .hubdb_core import hub as _H

WAKE_REF = "reconnected"
CARD_REF = "reconnect"
RECENT_S = 900  # a bot's task worked this recently is the one a connector failure stops
OWED = "fixed_at IS NOT NULL AND woke_at IS NULL AND ended IN ('fixed','canceled','removed')"


def secret_key(bot, env):
    """A credential's card key: per bot, since the grant is the bot's (Agent Ops may ask for two bots' on one task)."""
    return f"secret:{bot}:{env}"


def _present(c):
    return _H()._has_table(c, "task_reconnects")


def _live(alias="r"):
    """SQL for an open card that still stands, and its arguments: its task unfinished and still the owner's it was
    opened for, its bot not archived. Its person must also still read the task (`_reads`, in Python: privacy and
    org-chart reach are not SQL)."""
    H = _H()
    marks = ",".join("?" * len(H.ACTIVE_STATUSES))
    return (
        f"{alias}.fixed_at IS NULL AND EXISTS(SELECT 1 FROM tasks t WHERE t.id={alias}.task_id "
        f"AND t.owner_id={alias}.owner AND t.status IN ({marks})) AND NOT EXISTS(SELECT 1 FROM bots b "
        f"WHERE b.id={alias}.bot AND b.state='archived')"
    ), tuple(H.ACTIVE_STATUSES)


def person_for(c, settings, bot, task=None):
    """Who fixes the bot's accounts: its operator, else the company owner, as an actor, or None. For a card on `task`,
    the first of them who can read it: the card is in its thread."""
    from . import usage_limits

    H, email = _H(), getattr(settings, "owner_email", "") or ""
    if not email and settings is None:
        # A hook from hubdb has no settings: the owner record the company keeps.
        from .access import load_owner

        email = load_owner(c, type("NoSettings", (), {"owner_email": ""})())["email"]
    people = [p for p in (usage_limits.recipients(c, bot, email), usage_limits.recipients(c, None, email)) if p]
    for actor in dict.fromkeys(H.human_actor(p["id"]) for p in people):
        if task is None or H.task_private_readable(c, actor, task):
            return actor
    return None


def _bot_name(c, bot):
    return (_H().bot(c, bot) or {}).get("display_name") or bot


def runtime_name(runtime):
    from .bot_tools import HARNESS_NAMES

    return HARNESS_NAMES.get(runtime) or str(runtime or "").title() or "The AI model"


def line(c, bot, service, label, fix=None):
    """The card's one line: what stopped the bot."""
    name = _bot_name(c, bot)
    if service == "secret":
        return f"{name} needs {label} to go on."
    if service == "login":
        return f"{name} can't sign in to {label}."
    if service == "verify":
        link = (fix or {}).get("url") or ""
        if (fix or {}).get("subscription"):
            # Its refusal set the subscription to be reconnected (model_subscriptions.turn_rejected): a reply alone
            # does not make it payable again, a new sign-in does.
            where = f"Verify it at {link}" if link else "Open Antigravity signed in with that account to verify it"
            return (
                f"The Google account for {label} needs verification. {where}, sign the subscription in again in "
                "Settings > Providers, then reply here. The task can retry on an eligible spare before you reply."
            )
        where = f"Verify it at {link}" if link else "Open Antigravity on that computer to verify it"
        return (
            f"{name} can't go on until a person verifies the Google account for {label}. {where}, then reply here "
            "and it tries again."
        )
    if service == "access":
        return f"{name} asks for {label}."
    return f"{name} can't reach {label}."


def view(row):
    """The card as the thread draws it (message refs `reconnect`): status open, fixed, canceled, removed or retired."""
    return {
        "key": row["key"],
        "service": row["service"],
        "label": row["label"],
        "bot": row["bot"],
        "person": row["person"],
        "fix": json.loads(row["fix"] or "{}"),
        "status": (row.get("ended") or "fixed") if row.get("fixed_at") else "open",
        "fixed_at": row.get("fixed_at"),
    }


# ------------------------------------------------------------------------------------------------ writes
def open(c, task_id, bot, key, service, label, person, fix, message_id=None, owner=None):
    """Card the task for `person` to fix, once per task and key: a second failure finds the
    live card and changes nothing. `bot` is the bot the account is for; `owner` the task's owner (that bot, unless
    Agent Ops asks for another bot's credential). `message_id` is a card already posted (a credential card); otherwise
    one is written to `person` in the task's thread. Only a live task with that owner, and a person who can read it.
    Returns the row, or None."""
    H = _H()
    owner = owner or H.bot_actor(bot)
    row = H.task_untagged(c, task_id) if task_id else None
    if (
        not row
        or row["owner_id"] != owner
        or not H.is_bot(owner)
        or row["status"] not in H.ACTIVE_STATUSES
        or not person
        or not H.task_private_readable(c, person, row)
    ):
        return None
    found = c.execute(
        "SELECT * FROM task_reconnects WHERE task_id=? AND key=? AND fixed_at IS NULL", (task_id, key)
    ).fetchone()
    if found and found["owner"] == owner and not (message_id and found["message_id"] != message_id):
        return dict(found)
    # A new credential card for the same key (another person asked to save it) replaces the old card.
    if found:
        _retire(c, dict(found))
    # A closed card on the same key is history: this failure is a new card (an owed line about the old fix is moot).
    c.execute("DELETE FROM task_reconnects WHERE task_id=? AND key=?", (task_id, key))
    record = {
        "task_id": task_id,
        "key": key,
        "bot": bot,
        "owner": owner,
        "service": service,
        "label": label,
        "person": person,
        "fix": json.dumps(fix or {}),
        "message_id": message_id,
        "created_at": H.now(),
        "fixed_at": None,
        "ended": None,
    }
    card = {CARD_REF: view(record)}
    if message_id:
        c.execute(
            "UPDATE messages SET refs=json_set(coalesce(refs,'{}'),'$.reconnect',json(?)) WHERE id=?",
            (json.dumps(card[CARD_REF]), message_id),
        )
    else:
        sent = H._write_message(
            c,
            owner,
            person,
            line(c, bot, service, label, fix),
            H.conversation(c, row["conversation_id"]),
            "say",
            {"task": task_id, **card},
            None,
            None,
            delivered_at=H.now(),
        )
        record["message_id"] = sent["id"] if sent else None
    c.execute(
        "INSERT INTO task_reconnects(task_id,key,bot,owner,service,label,person,fix,message_id,created_at) "
        "VALUES(:task_id,:key,:bot,:owner,:service,:label,:person,:fix,:message_id,:created_at)",
        record,
    )
    H._recount(c, row["owner_id"])
    if key.startswith("login:"):
        # A bot already held for failed sign-ins has a Needs-you item of its own; this card asks for the same fix, so
        # that item closes and the card stands for both. The hold stays until the fix (`_release_sign_in_holds`), and
        # the item comes back if the card is retired first (`_unfold_hold`).
        from . import run_failures

        run_failures.fold_item(c, bot)
    H.event(c, H.TICO_ACTOR, "task.reconnect_wait", task_id, {"key": key, "bot": bot, "person": person})
    return record


def _unfold_hold(c, bot):
    """The last live login card of a bot still held for failed sign-ins went away unfixed: its own item is back."""
    if bot_open(c, bot, "login:"):
        return
    from . import run_failures

    hold = run_failures.get(c, bot)
    if hold.get("details", {}).get("error_class") == run_failures.SIGN_IN:
        run_failures.raise_hold_item(c, None, bot)


def _reads(c, row):
    """Whether the card's person can still read its task (a task made private, or a manager moved, may stop that)."""
    return _H().task_private_readable(c, row["person"], {"id": row["task_id"]})


def access_changed(c, task_id):
    """The task was made private (hubdb): a card whose person cannot read it now is retired (a credential card's request
    canceled) and opened again for the first fixer who can (`person_for`). A credential card is the bot's to ask again
    (a new request, through the API) and a Google card only its mailbox's person can fix, so those stay retired, and
    the task carries on once nothing pauses it."""
    if not _present(c):
        return
    H = _H()
    row = H.task_untagged(c, task_id)
    if not row:
        return
    live, args = _live()
    gone = [
        w
        for w in H._rows(
            c.execute(
                f"SELECT * FROM task_reconnects r WHERE r.task_id=? AND {live} ORDER BY r.created_at", (task_id, *args)
            )
        )
        if not _reads(c, w)
    ]
    for wait in gone:
        _retire(c, wait)
        person = person_for(c, None, wait["bot"], row) if wait["service"] == "login" else None
        if person:
            open(
                c,
                task_id,
                wait["bot"],
                wait["key"],
                wait["service"],
                wait["label"],
                person,
                json.loads(wait["fix"] or "{}"),
                owner=wait["owner"],
            )


def _close(c, wait, ended, at=None):
    """End an open card (fixed, canceled, removed or retired) and say so on its message. A retired card owes no wake."""
    H = _H()
    at = at or H.now()
    if (
        c.execute(
            "UPDATE task_reconnects SET fixed_at=?,ended=?,woke_at=? WHERE task_id=? AND key=? AND fixed_at IS NULL",
            (at, ended, at if ended == "retired" else None, wait["task_id"], wait["key"]),
        ).rowcount
        != 1
    ):
        return False
    if wait.get("message_id"):
        c.execute(
            "UPDATE messages SET refs=json_set(refs,'$.reconnect.status',?,'$.reconnect.fixed_at',?) "
            "WHERE id=? AND json_extract(refs,'$.reconnect') IS NOT NULL",
            (ended, at, wait["message_id"]),
        )
    return True


def _retire(c, wait):
    """The card stopped standing (its task ended or changed hands, its bot was archived): it asks nothing now, and a
    credential card's request is canceled, so nobody saves a credential the task no longer needs."""
    if not _close(c, wait, "retired"):
        return
    request = json.loads(wait.get("fix") or "{}").get("request")
    if request and _H()._has_table(c, "credential_requests"):
        if c.execute(
            "UPDATE credential_requests SET status='canceled',updated_at=? WHERE id=? AND status='pending'",
            (_H().now(), request),
        ).rowcount:
            _needs_moved(c, wait)
    if wait["key"].startswith("login:"):
        _unfold_hold(c, wait["bot"])


def key_people(c, requester, task_id=None):
    """Whose Needs you a pending key card may stand in (credential_cards.pending_for): its requester, and for a card in
    a task's thread every person, since anyone who manages its agent and reads the task may save it there. A change
    row names no card, so one too many costs a reread of that person's list and shows them nothing."""
    if not task_id:
        return [requester]
    return [requester, *(_H().human_actor(r[0]) for r in c.execute("SELECT id FROM humans"))]


def _needs_moved(c, wait):
    """Its key card left Needs you (views.needs_items lists a pending one), for everyone it stood before."""
    from . import events

    events.needs_moved(c, key_people(c, wait["person"], wait["task_id"]), "key")


def _standing(c, wait):
    """Whether a fix can go to this card's task now: "live", "gone" (retire it) or "unreachable" (its owner cannot
    take the wake now: the card stays open for a later fix or the task's next move)."""
    H = _H()
    row = H.task_untagged(c, wait["task_id"])
    if (
        not row
        or row["status"] not in H.ACTIVE_STATUSES
        or row["owner_id"] != wait["owner"]
        or any(
            (H.bot(c, slug) or {}).get("state") in (None, "archived")
            for slug in {wait["bot"], H.actor_id(row["owner_id"])}
        )
    ):
        return "gone"
    if not H._actor_exists(c, row["owner_id"]) or not H.task_private_readable(c, row["owner_id"], row):
        return "unreachable"
    return "live"


def fixed(c, key, bot=None, why=""):
    """The connection works again: every open card on `key` (only `bot`'s, when given) says so, and each task goes
    back to work with one wake once nothing else holds it (`deliver`). Returns the woken task ids."""
    H = _H()
    if not _present(c):
        return []
    where, args = ("AND bot=?", (key, bot)) if bot else ("", (key,))
    rows = H._rows(
        c.execute(
            f"SELECT * FROM task_reconnects WHERE key=? AND fixed_at IS NULL {where} ORDER BY created_at, task_id", args
        )
    )
    done, at = [], H.now()
    for wait in rows:
        standing = _standing(c, wait)
        if standing == "gone":
            _retire(c, wait)
        elif standing == "live" and _close(c, wait, "fixed", at):
            done.append(wait)
    _settle_requests(c, [w for w in done if w["service"] == "secret"], at)
    woken = [t for t in dict.fromkeys(w["task_id"] for w in done) if deliver(c, t, why=why)]
    _release_sign_in_holds(c, {w["bot"] for w in done if w["key"].startswith("login:")})
    return woken


def settle(c, task_id, key, ended="fixed"):
    """The task waiting on `key` ends with its fix (backend/reconnect_tasks.py closes it right after): its card says
    `ended` (fixed or retired) and owes no wake, since there is no work left to go back to. Whether a card was open."""
    if not _present(c):
        return False
    H = _H()
    wait = c.execute(
        "SELECT * FROM task_reconnects WHERE task_id=? AND key=? AND fixed_at IS NULL", (task_id, key)
    ).fetchone()
    if not wait:
        return False
    wait, at = dict(wait), H.now()
    if ended == "retired":
        _retire(c, wait)
    elif _close(c, wait, ended, at):
        c.execute("UPDATE task_reconnects SET woke_at=? WHERE task_id=? AND key=?", (at, task_id, key))
        _settle_requests(c, [wait] if wait["service"] == "secret" else [], at)
    H._recount(c, wait["owner"])
    return True


def _settle_requests(c, waits, at):
    """A secret saved through one task's card is saved for every task that asked for it: their cards stop asking."""
    if not waits or not _H()._has_table(c, "credential_requests"):
        return
    for wait in waits:
        request = json.loads(wait["fix"] or "{}").get("request")
        if request:
            if c.execute(
                "UPDATE credential_requests SET status='saved',updated_at=? WHERE id=? AND status='pending'",
                (at, request),
            ).rowcount:
                _needs_moved(c, wait)


def dropped(c, request_id, ended="canceled"):
    """The card a task waits on ended unanswered: the person canceled the credential card or declined the access
    (`canceled`), or the tool it asked for was deleted (`removed`). The wait ends, and the bot is told which."""
    H = _H()
    if not request_id or not _present(c):
        return []
    rows = H._rows(
        c.execute(
            "SELECT * FROM task_reconnects WHERE fixed_at IS NULL AND json_extract(fix,'$.request')=?", (request_id,)
        )
    )
    closed = [w for w in rows if _close(c, w, ended)]
    return [w["task_id"] for w in closed if deliver(c, w["task_id"], why=ended)]


def _said(c, wait):
    if wait["ended"] == "removed":
        return f"{wait['label']}: the tool was removed."
    if wait["ended"] == "canceled" and wait["service"] == "access":
        return f"{wait['label']} was declined."
    if wait["ended"] == "canceled":
        return f"{_H().actor_name(c, wait['person'])} canceled the card for {wait['label']}: it was not saved."
    if wait["service"] == "verify":
        # A turn on that login worked; Tico cannot tell which Google account it signed in with, so it says only that.
        return f"A turn on {wait['label']} worked again."
    done = {"secret": "saved", "access": "granted"}.get(wait["service"], "reconnected")
    return f"{wait['label']} is {done}."


def _claim_owed(c, task_id, owner):
    """The fixed, canceled or removed cards on the task whose wake is still owed to `owner`, claimed for this one wake: a
    card opened for another owner is that owner's news, never the task's next owner's."""
    H = _H()
    owed = H._rows(
        c.execute(
            f"SELECT * FROM task_reconnects WHERE task_id=? AND owner=? AND {OWED} ORDER BY fixed_at, key",
            (task_id, owner),
        )
    )
    at = H.now()
    return [
        w
        for w in owed
        if c.execute(
            f"UPDATE task_reconnects SET woke_at=? WHERE task_id=? AND key=? AND {OWED}", (at, task_id, w["key"])
        ).rowcount
        == 1
    ]


def _unclaim(c, waits):
    for w in waits:
        c.execute("UPDATE task_reconnects SET woke_at=NULL WHERE task_id=? AND key=?", (w["task_id"], w["key"]))


def deliver(c, task_id, why=""):
    """The task's owed reconnect wake, once no other card stands on it: ONE wake with every owed line. Another open
    card keeps it owed: the last to be fixed delivers it. Answers whether it woke the task."""
    H = _H()
    row = H.task_untagged(c, task_id)
    if not row or row["status"] not in H.ACTIVE_STATUSES or pending(c, task_id):
        return False
    if not c.execute(
        f"SELECT 1 FROM task_reconnects WHERE task_id=? AND owner=? AND {OWED} LIMIT 1", (task_id, row["owner_id"])
    ).fetchone():
        return False
    if not H._actor_exists(c, row["owner_id"]) or not H.task_private_readable(c, row["owner_id"], row):
        return False
    owed = _claim_owed(c, task_id, row["owner_id"])
    if not owed:
        return False
    said = " ".join(_said(c, w) for w in owed)
    H._recount(c, row["owner_id"])
    keys = [w["key"] for w in owed]
    H.event(c, H.TICO_ACTOR, "task.reconnected", row["id"], {"keys": keys, "why": why})
    head = "Reconnected" if all(w["ended"] == "fixed" for w in owed) else "Reconnect card closed"
    if all(w["service"] == "access" for w in owed):
        head = "Access granted" if all(w["ended"] == "fixed" for w in owed) else "Access request closed"
    text = f"{head}: {row['title']}\n{said} Continue."
    if not H._wake(
        c,
        row,
        row["owner_id"],
        text,
        refs={WAKE_REF: keys[0], "reconnects": keys},
        trigger="status_or_relation",
        source=keys[0],
    ):
        _unclaim(c, owed)
        return False
    return True


def fold_into(c, task_row, body, refs):
    """A wake to a task's owner while a reconnect wake is owed and no card still stands: the owed lines ride on it, so
    the bot hears them once and is not woken twice (H._wake). Returns (body, refs)."""
    if (
        (refs or {}).get(WAKE_REF)
        or not _present(c)
        or not c.execute(
            f"SELECT 1 FROM task_reconnects WHERE task_id=? AND owner=? AND {OWED} LIMIT 1",
            (task_row["id"], task_row.get("owner_id")),
        ).fetchone()
    ):
        return body, refs
    # Another card still stands: the wake its fix sends carries the news.
    if pending(c, task_row["id"]):
        return body, refs
    owed = _claim_owed(c, task_row["id"], task_row.get("owner_id"))
    if not owed:
        return body, refs
    return (f"{body}\n{' '.join(_said(c, w) for w in owed)}", {**(refs or {}), "reconnects": [w["key"] for w in owed]})


def _release_sign_in_holds(c, bots):
    """A bot held for failed runs whose cause was the sign-in just fixed goes again now, not at its next try."""
    from . import run_failures

    for bot in sorted(bots or ()):
        hold = run_failures.get(c, bot)
        if run_failures.is_held(hold) and hold["details"].get("error_class") == run_failures.SIGN_IN:
            run_failures.release(c, _H().TICO_ACTOR, bot)


def moved(c, task_id, field, old, new):
    """A task's status or owner changed (H._task_event): an unfinished task's cards stand only with the owner they
    were opened for; an ended task's cards are retired (task_effects calls this on every move and reassign)."""
    if old == new or field not in ("status", "owner") or not _present(c):
        return
    H = _H()
    if field == "status" and new in H.ACTIVE_STATUSES:
        return
    rows = H._rows(c.execute("SELECT * FROM task_reconnects WHERE task_id=? AND fixed_at IS NULL", (task_id,)))
    for wait in rows:
        if field == "status" or wait["owner"] != new:
            _retire(c, wait)
    # A fix still owed as a wake is news for the owner it was opened for, on a task still going: not after that.
    c.execute(
        f"UPDATE task_reconnects SET woke_at=? WHERE task_id=? AND {OWED}"
        + ("" if field == "status" else " AND owner<>?"),
        (H.now(), task_id) + (() if field == "status" else (new,)),
    )


def bot_gone(c, bot):
    """The bot was archived (settings_admin.archive_bot): the cards for its accounts ask nothing now. A task another
    bot owns that was paused only on one (Agent Ops asking for its credential) carries on."""
    if not _present(c):
        return
    for wait in _H()._rows(c.execute("SELECT * FROM task_reconnects WHERE bot=? AND fixed_at IS NULL", (bot,))):
        _retire(c, wait)


# ------------------------------------------------------------------------------------------------ reads
def pending(c, task_id):
    """The standing card on this task, as `view` draws it, or None."""
    if not _present(c):
        return None
    live, args = _live()
    for row in c.execute(
        f"SELECT * FROM task_reconnects r WHERE r.task_id=? AND {live} ORDER BY r.created_at", (task_id, *args)
    ).fetchall():
        if _reads(c, row):
            return view(dict(row))
    return None


def tasks_for(c, person):
    """The open tasks with a standing card `person` fixes, oldest card first."""
    if not _present(c):
        return []
    H = _H()
    live, args = _live()
    found = sorted(
        (r["created_at"], r["task_id"])
        for r in c.execute(
            f"SELECT r.task_id, min(r.created_at) AS created_at, r.person FROM task_reconnects r WHERE r.person=? AND {live} "
            "GROUP BY r.task_id",
            (person, *args),
        ).fetchall()
        if _reads(c, r)
    )
    rows = (H.task(c, task_id) for _, task_id in found)
    return [t for t in rows if t and t["status"] == "open"]


def hold(c, task_id):
    """The standing card as a Paused cause: {"why", "on", "what"} (what is missing, who fixes it, the fix), or
    None."""
    card = pending(c, task_id)
    if not card:
        return None
    verb = {"secret": "save", "access": "grant", "verify": "verify"}.get(card["service"], "reconnect")
    done = {"secret": "saved", "access": "granted", "verify": "verified"}.get(card["service"], "reconnected")
    return {"why": f"{card['label']} to be {done}", "on": card["person"], "what": f"{verb} {card['label']}"}


def for_tasks(c, task_ids, person):
    """{task id: the oldest standing card `person` fixes on it} for the tasks among `task_ids` that have one: Needs
    you's cards in one read. Per person: two people may each have a card on one task."""
    ids = [t for t in dict.fromkeys(task_ids) if t]
    if not ids or not _present(c):
        return {}
    live, args = _live()
    out = {}
    for part in _H().chunks(ids):
        marks = ",".join("?" * len(part))
        for row in c.execute(
            f"SELECT * FROM task_reconnects r WHERE r.task_id IN ({marks}) AND r.person=? AND {live} "
            "ORDER BY r.created_at",
            (*part, person, *args),
        ).fetchall():
            if row["task_id"] not in out and _reads(c, row):
                out[row["task_id"]] = view(dict(row))
    return out


def card_of(c, message_id):
    """Whether this message is a reconnect card (a credential card in a task's thread is one)."""
    if not message_id or not _present(c):
        return False
    return c.execute("SELECT 1 FROM task_reconnects WHERE message_id=? LIMIT 1", (message_id,)).fetchone() is not None


def bot_open(c, bot, prefix):
    """Whether the bot has a standing card on a task it owns whose key starts with `prefix` ("login:"): that cause
    already has a person. Kept for the snapshot (read_cache), where `prime_open` reads it for many bots at once."""
    if not _present(c):
        return False
    from . import read_cache

    def read():
        live, args = _live()
        return tuple(
            c.execute(
                f"SELECT r.task_id, r.person FROM task_reconnects r WHERE r.bot=? AND r.owner=? AND r.key LIKE ? "
                f"AND {live}",
                (bot, _H().bot_actor(bot), prefix.replace("%", "") + "%", *args),
            ).fetchall()
        )

    return any(_reads(c, r) for r in read_cache.value(c, ("bot_open", bot, prefix), read, shared=True))


def prime_open(c, bots, prefix):
    """`bot_open`'s cards for every bot in `bots` in one read, kept for the snapshot: a pass that asks each bot whether
    it can run reads none of them again."""
    from . import read_cache

    values = read_cache.cache(c)
    bots = [b for b in dict.fromkeys(bots) if b and ("bot_open", b, prefix) not in (values or {})]
    if values is None or not bots or not _present(c):
        return
    live, args = _live()
    found = {b: [] for b in bots}
    for row in c.execute(
        f"SELECT r.bot, r.task_id, r.person FROM task_reconnects r WHERE r.bot IN (SELECT value FROM json_each(?)) "
        f"AND r.owner='bot:' || r.bot AND r.key LIKE ? AND {live}",
        (json.dumps(bots), prefix.replace("%", "") + "%", *args),
    ).fetchall():
        found[row[0]].append(row)
    for bot, rows in found.items():
        values[("bot_open", bot, prefix)] = tuple(rows)


def request_of(c, task_id, key):
    """The credential request the task's standing card on `key` is, if it is still pending: the card to reuse."""
    if not _present(c) or not _H()._has_table(c, "credential_requests"):
        return None
    live, args = _live()
    row = c.execute(
        f"SELECT q.*, r.person AS card_person FROM task_reconnects r JOIN credential_requests q "
        f"ON q.id=json_extract(r.fix,'$.request') WHERE r.task_id=? AND r.key=? AND q.status='pending' "
        f"AND {live}",
        (task_id, key, *args),
    ).fetchone()
    if not row or not _reads(c, {"person": row["card_person"], "task_id": task_id}):
        return None
    found = dict(row)
    found.pop("card_person")
    return found


def waited_requests(c, bot, env):
    """The pending credential requests for `bot`'s `env` that a standing card waits on: a newer ask leaves them be."""
    if not _present(c):
        return set()
    live, args = _live()
    return {
        r["request"]
        for r in c.execute(
            f"SELECT json_extract(r.fix,'$.request') AS request, r.task_id, r.person FROM task_reconnects r "
            f"WHERE r.bot=? AND r.key=? AND {live}",
            (bot, secret_key(bot, env), *args),
        ).fetchall()
        if _reads(c, r)
    }


# ------------------------------------------------------------------------------------------------ the hooks
DEFAULT_PROFILE = "_default"  # the computer's own login: profile names are [a-z0-9-], so no profile is called this


def login_key(runner_id, runtime, profile=""):
    return f"login:{runner_id}:{runtime}:{profile or DEFAULT_PROFILE}"


def verify_key(runner_id, runtime, profile="", subscription=""):
    """A verify card's key: the company subscription the turn signed in with, else the computer's login."""
    if subscription:
        return f"verify:subscription:{subscription}"
    return f"verify:{runner_id}:{runtime}:{profile or DEFAULT_PROFILE}"


def _login_card(c, settings, bot, runner_id, runtime, task_id, profile, key, service, extra=None):
    if not task_id or not runtime:
        return None
    task = _H().task_untagged(c, task_id)
    machine = (c.execute("SELECT label FROM runners WHERE id=?", (runner_id,)).fetchone() or [runner_id])[0]
    label = f"{runtime_name(runtime)} on {machine}" + (f" ({profile})" if profile else "")
    return open(
        c,
        task_id,
        bot,
        key,
        service,
        label,
        person_for(c, settings, bot, task) if task else None,
        {
            "kind": service,
            "runner": runner_id,
            "runtime": runtime,
            "machine": machine,
            "profile": profile or "",
            **(extra or {}),
        },
    )


def login_refused(c, settings, bot, runner_id, runtime, task_id, profile=""):
    """A run on `task_id` ended because the provider refused the computer's sign-in or key for `runtime` on `profile`
    ("" for the computer's own login)."""
    return _login_card(
        c, settings, bot, runner_id, runtime, task_id, profile, login_key(runner_id, runtime, profile), "login"
    )


LINK_CHARS = 2048


def google_link(link):
    """Whether `link` is an https link on Google's own host (google.com or a subdomain), with no user part, port or
    spaces: the only verification link a card passes on (runner-rs hosts/antigravity.rs `google_link`)."""
    from urllib.parse import urlsplit

    if (
        not isinstance(link, str)
        or not link
        or len(link) > LINK_CHARS
        or any(ch.isspace() or ord(ch) < 32 for ch in link)
    ):
        return False
    import re

    try:
        parts = urlsplit(link)
    except ValueError:  # an unmatched [ in the host
        return False
    # The whole authority is a plain host name: no user part, port, escape or backslash, which a browser may read as
    # the end of the host (https://acme.example\\.google.com opens acme.example).
    host = parts.netloc.lower()
    return (
        parts.scheme == "https"
        and re.fullmatch(r"[a-z0-9.-]+", host) is not None
        and (host == "google.com" or host.endswith(".google.com"))
    )


def _subscription_card(c, settings, bot, runtime, task_id, subscription, key, link):
    """The verify card for a company subscription: for its owner when they can read the task (their Google account),
    else for whoever fixes the bot's accounts."""
    H = _H()
    task = H.task_untagged(c, task_id) if task_id else None
    if not task or not runtime:
        return None
    owner = subscription.get("owner_id") or ""
    person = owner if owner.startswith("human:") and H.task_private_readable(c, owner, task) else None
    label = f"the {runtime_name(runtime)} subscription {subscription.get('name') or ''}".rstrip()
    return open(
        c,
        task_id,
        bot,
        key,
        "verify",
        label,
        person or person_for(c, settings, bot, task),
        {"kind": "verify", "runtime": runtime, "subscription": subscription["id"], "url": link},
    )


def verify_needed(c, settings, bot, runner_id, runtime, task_id, profile="", link="", subscription=None):
    """A run on `task_id` ended because the provider wants a person to verify the account `runtime` signs in with: the
    company `subscription` the turn was handed, else the computer's login on `profile`. A card with the provider's link
    (none unless it is Google's own, `google_link`). Each such failure marks the card (`fix.failed_at`), and the task's
    turn waits until a person writes on the task after it or a spare plan can run it (`verify_waits`)."""
    link = link if google_link(link) else ""
    key = verify_key(runner_id, runtime, profile, subscription["id"] if subscription else "")
    standing = c.execute(
        "SELECT * FROM task_reconnects WHERE task_id=? AND key=? AND fixed_at IS NULL", (task_id, key)
    ).fetchone()
    if standing and link and json.loads(standing["fix"] or "{}").get("url") != link:
        # A new link (the first refusal had none, or the old one lapsed): the person gets a card with this one.
        _retire(c, dict(standing))
    record = (
        _subscription_card(c, settings, bot, runtime, task_id, subscription, key, link)
        if subscription
        else _login_card(c, settings, bot, runner_id, runtime, task_id, profile, key, "verify", {"url": link})
    )
    if record:
        c.execute(
            "UPDATE task_reconnects SET fix=json_set(fix,'$.failed_at',?) WHERE task_id=? AND key=? AND fixed_at IS NULL",
            (_H().now(), task_id, key),
        )
    return record


# A task's open verify card, if any (`verify_waits`): read once a snapshot, for every queued job at once (`prime_verify`).
VERIFY_SQL = "SELECT task_id FROM task_reconnects WHERE task_id=? AND key LIKE 'verify:%' AND fixed_at IS NULL LIMIT 1"


def prime_verify(c, task_ids):
    """Read which of these tasks have an open verify card in one statement, so the claim's per-job `verify_waits`
    reads none of them again (execution.prime_job_checks)."""
    from .read_cache import prime

    ids = sorted({t for t in task_ids if t})
    if not ids or not _present(c):
        return
    found = {}
    for part in _H().chunks(ids):
        for row in c.execute(
            "SELECT task_id FROM task_reconnects WHERE key LIKE 'verify:%%' AND fixed_at IS NULL AND task_id IN (%s)"
            % ",".join("?" * len(part)),
            part,
        ):
            found.setdefault(row["task_id"], row)
    prime(c, VERIFY_SQL, {(t,): found.get(t) for t in ids})


def verify_waits(c, task_id, *, runtime="", payer=None):
    """Whether the task's turn waits for a person to verify an account (`verify_needed`): its card stands and nobody
    has written on the task since the last turn the provider refused for it. Retrying before then is refused the same
    way, so a person's message is the one sign the account may be verified. A claim paid by a different plan may
    pass a refused subscription of the same `runtime`."""
    from .model_subscriptions import owned
    from .read_cache import one

    if not task_id or not _present(c) or one(c, VERIFY_SQL, (task_id,)) is None:
        return False
    H = _H()
    live, args = _live()
    rows = c.execute(
        f"SELECT r.fix FROM task_reconnects r WHERE r.task_id=? AND r.key LIKE 'verify:%' AND {live}",
        (task_id, *args),
    ).fetchall()
    spare = payer["id"] if payer and owned(payer["kind"]) else ""
    failures = []
    for row in rows:
        fix = json.loads(row["fix"] or "{}")
        subscription = fix.get("subscription")
        if spare and subscription and subscription != spare and fix.get("runtime") == runtime:
            continue
        failures.append(fix.get("failed_at") or "")
    if not failures:
        return False
    since = max(failures)
    task = H.task_untagged(c, task_id)
    if not task or not task.get("conversation_id"):
        return True
    # Only a message about this task: assistant tasks can share a person's chat (hubdb MESSAGE_TASK_SQL).
    wrote = c.execute(
        "SELECT 1 FROM messages m JOIN conversations cv ON cv.id=m.conversation_id WHERE m.conversation_id=? "
        f"AND m.created_at>? AND {H.typed_by_person_sql()} AND ({H.MESSAGE_TASK_SQL})=? LIMIT 1",
        (task["conversation_id"], since, task_id),
    ).fetchone()
    return wrote is None


def login_works(c, runner_id, logins):
    """The computer's report, or a completed run on it: each (runtime, profile) of `logins` is signed in there again."""
    if not _present(c):
        return []
    woken = []
    for runtime, profile in logins:
        woken += fixed(c, login_key(runner_id, runtime, profile), why="signed_in")
    return woken


def turn_worked(c, runner_id, runtime, profile="", subscription=""):
    """A turn on that login (or company `subscription`) completed, a fallback's included: its verify card ends. Only a
    run says so: a heartbeat sees agy signed in either way (`login_report`)."""
    return fixed(c, verify_key(runner_id, runtime, profile, subscription), why="worked") if _present(c) else []


def run_works(c, runner_id, runtime, profile=""):
    """A run on the computer's login completed: it is signed in (`login_works`), and its verify card ends."""
    woken = login_works(c, runner_id, [(runtime, profile)])
    woken += turn_worked(c, runner_id, runtime, profile)
    return list(dict.fromkeys(woken))


def _login_state(readiness, runtime, profile):
    """The computer's report row for one login (runner-rs/src/readiness.rs): its own login is `profiles[""]`, or the
    runtime's row when it reports only that one; a named profile is its own `profiles` row, or the own login's when
    it is the computer's named home (`computer_profile`) or shares that login (`shared_login`). {} when unreported."""
    state = ((readiness or {}).get("runtimes") or {}).get(runtime)
    state = state if isinstance(state, dict) else {}
    rows = state.get("profiles") if isinstance(state.get("profiles"), dict) else None
    own = (rows.get("") if rows is not None else state) or {}
    if not profile:
        return own
    row = (rows or {}).get(profile)
    if isinstance(row, dict) and row:
        return own if row.get("shared_login") is True else row
    return own if profile == (readiness or {}).get("computer_profile") else {}


def login_report(c, runner_id, readiness):
    """A computer's heartbeat changed what it reports: the logins it now says are ready end their cards. A
    runtime-wide ready says nothing of a named profile (`_login_state`)."""
    if not _present(c):
        return []
    ready = []
    for (fix,) in c.execute(
        "SELECT DISTINCT fix FROM task_reconnects WHERE fixed_at IS NULL AND key LIKE ?", (f"login:{runner_id}:%",)
    ).fetchall():
        fix = json.loads(fix or "{}")
        runtime, profile = fix.get("runtime"), fix.get("profile") or ""
        if _login_state(readiness, runtime, profile).get("authenticated") == "ready":
            ready.append((runtime, profile))
    return login_works(c, runner_id, list(dict.fromkeys(ready)))


def _accounts(values):
    return list(dict.fromkeys(str(a).strip().lower() for a in values or () if a and str(a).strip()))


def google_report(c, service, refused, listed=(), ok=None):
    """One connector health report for `service` (mail or calendar): `refused` are the accounts whose Google sign-in
    it was refused, `listed` every account it reports failing for any reason. A refused account's tasks get a card.
    An account this service refused before works again for it when `ok` names it as read by the reporting computer
    (plan v4 P, v5 T: the caller passes only accounts no other fresh computer still fails). Without `ok` (an older
    runner), it works again when no longer listed."""
    H = _H()
    refused = _accounts(refused)
    listed = set(_accounts(listed)) | set(refused)
    for account in refused:
        c.execute(
            "INSERT INTO google_signin_refusals(account,service,created_at) VALUES(?,?,?) "
            "ON CONFLICT(account,service) DO UPDATE SET created_at=excluded.created_at",
            (account, service, H.now()),
        )
    opened = google_failing(c, refused)
    read = None if ok is None else set(_accounts(ok))
    good = [
        a
        for (a,) in c.execute("SELECT account FROM google_signin_refusals WHERE service=?", (service,)).fetchall()
        if a not in listed and (read is None or a in read)
    ]
    google_good(c, service, good)
    return opened


def google_good(c, service, accounts):
    """`service` just worked for these accounts (a clean report, a mailbox synced, a calendar published): what it
    refused for them is cleared, and an account no service still refuses is reconnected. Returns the woken tasks."""
    if not _present(c):
        return []
    woken = []
    for account in _accounts(accounts):
        c.execute("DELETE FROM google_signin_refusals WHERE account=? AND service=?", (account, service))
        if not c.execute("SELECT 1 FROM google_signin_refusals WHERE account=? LIMIT 1", (account,)).fetchone():
            woken += fixed(c, "google:" + account, why=service)
    return woken


def google_connected(c, account):
    """The person connected the mailbox again (backend/google_connect.py): every refusal for it is past."""
    if not account or not _present(c):
        return []
    account = str(account).strip().lower()
    c.execute("DELETE FROM google_signin_refusals WHERE account=?", (account,))
    return fixed(c, "google:" + account, why="connected")


def google_failing(c, accounts):
    """The connector says these mailboxes' Google sign-in was refused: the bots that read each one stop on the tasks
    they are working, or worked in the last RECENT_S. Those are the person's message bot, each bot holding a grant on the
    mailbox (backend/modules/channels/mail/mailbox_access.py), and the Assistant on the tasks it works for that person
    (their routines' turns are theirs: hubdb_tasks `routine_for`), since it reads mail as them. The card goes to the
    mailbox's person, who alone connects it; a mailbox with no person has no card."""
    from . import channel_hooks

    H = _H()
    accounts = set(_accounts(accounts))
    if not accounts:
        return []
    mail = channel_hooks.mail()
    readers = {}  # address -> {"person": person id, "bots": [bot id]}
    for box in mail.person_mailboxes(c):
        address = str(box["address"]).lower()
        if address in accounts:
            entry = readers.setdefault(address, {"person": box["person_id"], "bots": []})
            if box["bot"]:
                entry["bots"].append(box["bot"])
    for bot, addresses in mail.bot_mailboxes(c).items():
        for address in addresses:
            if address in accounts:
                row = mail.row(c, address)
                entry = readers.setdefault(address, {"person": (row or {}).get("person_id"), "bots": []})
                entry["bots"].append(bot)
    assistant = H.assistant_actor(c)
    opened = []
    since = H.shift(H.now(), seconds=-RECENT_S)
    for address in sorted(readers):
        person = readers[address]["person"]
        if not person:
            continue
        work: list[tuple[str, str, str | None]] = [
            (bot, H.bot_actor(bot), None) for bot in dict.fromkeys(readers[address]["bots"])
        ]
        work.append((H.actor_id(assistant), assistant, H.human_actor(person)))
        for bot, owner, requester in work:
            for (task_id,) in c.execute(
                "SELECT DISTINCT u.task_id FROM attempts u JOIN tasks t ON t.id=u.task_id WHERE u.bot_id=? "
                "AND t.owner_id=? AND (? IS NULL OR t.requester_id=?) "
                "AND u.created_at>? AND (u.settled_at IS NULL OR u.settled_at>?)",
                (bot, owner, requester, requester, H.shift(since, hours=-6), since),
            ).fetchall():
                row = open(
                    c,
                    task_id,
                    bot,
                    "google:" + address,
                    "google",
                    f"Google ({address})",
                    H.human_actor(person),
                    {"kind": "google", "account": address},
                )
                if row:
                    opened.append(task_id)
    return list(dict.fromkeys(opened))  # the Assistant as a person's message bot finds its tasks twice


def secret_stored(c, bot, env):
    """The variable `env` now reaches `bot` (stored for it, or granted to it)."""
    if not env or not bot:
        return []
    return fixed(c, secret_key(bot, env), bot=bot, why="credential")
