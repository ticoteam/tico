"""Conversation-mode policy for private assistant rooms and shared bot rooms."""

import json

from . import bot_access as A
from . import read_cache
from .store import H, P, Problem, encode
from . import bot_settings as BS


PERSONAL = "personal"
SHARED = "shared"
# A person's private rooms with the Assistant (backend/assistant.py): Main (`main_assistant_room`) and any other thread
# they open beside it; distinct from the room the person's tasks for the assistant bot land in, so their history is
# only what they said to it.
ASSISTANT_ROOM = "assistant"
# A message a person sent by hand (no `via`) or with their personal token ("token"): their own words. Anything else
# was written in their name by the Assistant, Agent Ops, a relay or a tool (hubdb._write_message refs.via).
OWN_VIA = (None, "", "token")
# The one private room each person has with the Librarian (backend/librarian.py): their Ask the Librarian questions.
DOCS_ROOM = "docs"


def personal_root(c, conversation):
    """Whether a room is a person's own (`PERSONAL`) or hangs off one: a sub-thread's root decides, and a root that is
    gone counts as one. The Assistant's turn there is a personal claim (backend/execution.py)."""
    if not conversation:
        return False
    if conversation.get("scope") == PERSONAL:
        return True
    root = conversation.get("root_id")
    if not root or root == conversation.get("id"):
        return False
    found = H.conversation(c, root)
    return not found or found.get("scope") == PERSONAL


def personal_run(c, assistant_bot, bot, conversation, task):
    """Whether a run is the Assistant's for one person: in their own room or a sub-thread of one (`personal_root`), or on
    a private task, which the Assistant holds only as a person's own message routine's turn
    (hubdb.refuse_shared_assistant). Its claim says `personal`, and it is issued no git credential. A voice session in a
    call in their own room is one too, pinned at its claim (`pin_call_lease`)."""
    return bot == assistant_bot and (personal_root(c, conversation) or bool(task and H.task_private(c, task)))


def assistant_room_owner(root):
    """The person whose own private Assistant chat this root is, or "": scope and stored audience personal (a row with
    none stored reads as its scope says, threads.audience_of), the Assistant's room key, a person as owner. The one test
    call_person and threads.refuse_while_private_call share."""
    from . import threads

    person = str((root or {}).get("owner_id") or "")
    if (
        not root
        or root.get("scope") != PERSONAL
        or root.get("room_key") != ASSISTANT_ROOM
        or threads.audience_of(root) != "personal"
        or not H.is_human(person)
    ):
        return ""
    return person


CALL_LEASE = "attempt.call_personal"  # event: target the attempt, detail {"person"}; written once, at its claim
# event: target the call; someone was taken out of its meeting (live_meetings change_access), so it was not one person's
# alone, whatever its meeting's rows say after (`call_person`).
CALL_SHARED = "call.meeting_shared"


def call_person(c, job_id):
    """The person the shared Assistant's voice session (job `job_id`) may be claimed for, or "". Only a job Tico
    dispatched itself counts: the call's `voice_job`, which call_sessions.ensure writes, or, on a runner with no resident
    voice, a turn's own job (live_meetings._dispatch_turn) in the meeting's conversation that holds that turn's claim;
    never a ref a message carries (the ref only says where to look: the meeting's own rows must name the job). Its call
    is a live Tico Meet one that speaks its replies (as call_sessions.ensure and calls.voice_call require), in that
    person's own Assistant room (or a sub-thread of it), which grants no other person or group a read, nobody else has
    been in the call or its meeting (one taken out of the meeting since still counts: `CALL_SHARED`) and no other agent
    is attached. Read by primary keys: an ordinary job stops at its own message."""
    bot = H.actor_id(H.assistant_actor(c))
    row = c.execute(
        "SELECT s.id,s.thread_id,s.live_meeting_id FROM jobs j JOIN messages m ON m.id=j.message_id "
        "JOIN live_meeting_bots b ON b.meeting_id=json_extract(m.refs,'$.live_meeting.meeting_id') AND b.bot=? "
        "AND (b.voice_job=j.id OR m.conversation_id=b.conversation_id AND EXISTS (SELECT 1 FROM live_meeting_turns t "
        "WHERE t.id=json_extract(m.refs,'$.live_meeting.turn_id') AND t.meeting_id=b.meeting_id AND t.bot=b.bot "
        "AND t.claim_owner='job:'||j.id)) "
        "JOIN calls s ON s.live_meeting_id=b.meeting_id AND s.state='live' AND s.ending_at IS NULL "
        "AND s.provider='tico' AND s.speak_replies<>0 "
        "WHERE j.id=? AND j.bot_id=? AND m.sender_id=?",
        (bot, job_id, bot, H.TICO_ACTOR),
    ).fetchone()
    room = (H.conversation(c, row["thread_id"]) or {}) if row else {}
    root = (H.conversation(c, room["root_id"]) or {}) if room.get("root_id") not in (None, room.get("id")) else room
    person = assistant_room_owner(root)
    parties = root.get("participants") or []
    parties = H._json(parties, []) if isinstance(parties, str) else parties
    if not person or any(p not in (person, "bot:" + bot) for p in parties):
        return ""  # a stored participant but the person and the Assistant reads the room too
    # Any member but the person and the Assistant reads the room: a person, a group, or another bot. The call's meeting
    # is private and names nobody else either.
    meeting = row["live_meeting_id"]
    others = c.execute(
        "SELECT 1 FROM thread_members WHERE thread_id IN (?,?) AND actor NOT IN (?,?) "
        "UNION ALL SELECT 1 FROM call_participants WHERE call_id=? AND actor<>? "
        "UNION ALL SELECT 1 FROM live_meeting_bots WHERE meeting_id=? AND bot<>? "
        "UNION ALL SELECT 1 FROM live_meeting_access WHERE meeting_id=? AND actor<>? "
        "UNION ALL SELECT 1 FROM live_meeting_humans WHERE meeting_id=? AND actor<>? "
        "UNION ALL SELECT 1 FROM live_meetings WHERE id=? AND (visibility<>'private' OR owner_actor<>?) "
        "UNION ALL SELECT 1 FROM events WHERE action=? AND target=? LIMIT 1",
        (
            root["id"],
            room["id"],
            person,
            "bot:" + bot,
            row["id"],
            person,
            meeting,
            bot,
            meeting,
            person,
            meeting,
            person,
            meeting,
            person,
            CALL_SHARED,
            row["id"],
        ),
    ).fetchone()
    return "" if others else person


def pin_call_lease(c, attempt_id, job_id):
    """At a claim: when the lease is the Assistant's voice session in a call that is its person's alone
    (`call_person`), record that person against it, once; returns them, or "". The lease is a personal one for its whole
    life from then on (`personal_attempt`: no git credential), and reads as them only while the call still qualifies
    (`run_scope`)."""
    person = call_person(c, job_id)
    if person and not pinned_person(c, attempt_id):
        H.event(c, H.TICO_ACTOR, CALL_LEASE, attempt_id, {"person": person})
    return person


def assistant_root(c, conversation_id):
    """The person's own Assistant room a conversation is, or hangs off as a sub-thread (its root decides), or None. A
    closed sub-thread or root is no one's chat."""
    room = H.conversation(c, conversation_id) or {}
    root = room
    if room.get("scope") != PERSONAL and room.get("root_id") and room["root_id"] != room.get("id"):
        root = H.conversation(c, room["root_id"]) or {}
    if root.get("scope") != PERSONAL or root.get("room_key") != ASSISTANT_ROOM:
        return None
    return None if room.get("closed_at") or root.get("closed_at") else root


def assistant_origin(conn):
    """The Assistant room of the active turn, a cited call in that room, or the card just confirmed."""
    run = H.RUN.get()
    if run:
        row = conn.execute(
            "SELECT a.bot_id, m.conversation_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
            "JOIN messages m ON m.id=j.message_id WHERE a.id=?",
            (run,),
        ).fetchone()
        if row and H.bot_actor(row["bot_id"]) == H.assistant_actor(conn):
            room = assistant_root(conn, row["conversation_id"])
            person = pinned_person(conn, run) if not room else ""
            if person:
                from types import SimpleNamespace

                from . import assistant

                spoken = assistant.call_turn(conn, SimpleNamespace(attempt_id=run, actor=person))
                said = assistant.cited_message(conn, spoken["cited"]) if spoken else None
                room = assistant_root(conn, said["conversation_id"]) if said else None
            if room:
                return room["id"]
    origin = H.DELEGATION_ORIGIN.get() or {}
    if origin.get("kind") == "confirm_card" and origin.get("cited"):
        card = conn.execute("SELECT conversation_id FROM assistant_actions WHERE id=?", (origin["cited"],)).fetchone()
        room = assistant_root(conn, card["conversation_id"]) if card else None
        if room:
            return room["id"]
    return None


def main_assistant_room(c, person):
    """A person's Main Assistant thread: their oldest open, undeleted, unarchived Assistant room, or None. Writes are
    serialized and `assistant.ensure_room` looks again inside its write, so a person never gets two at once; every later
    one is a thread they opened beside it. When Main is deleted the next oldest open one is Main; an archived thread never
    is, and with none left `ensure_room` opens a new Main."""
    found = main_assistant_id(c, person)
    return H.conversation(c, found) if found else None


def main_assistant_id(c, person):
    """The id of `main_assistant_room`, or None: read once per person in a snapshot (read_cache; a write reads it again).
    Ties on created_at (Main and a thread opened in one write) go to the first inserted. The literal scope and open test
    let the query use one_active_personal_room."""

    def read():
        row = c.execute(
            "SELECT id FROM conversations WHERE scope='personal' AND owner_id=? AND room_key=? AND closed_at IS NULL "
            "AND deleted_at IS NULL AND archived_at IS NULL ORDER BY created_at, rowid LIMIT 1",
            (person, ASSISTANT_ROOM),
        ).fetchone()
        return row["id"] if row else None

    return read_cache.value(c, ("assistant_main", person), read, True)


def side_assistant_sql(root):
    """SQL that holds when `root`, an SQL expression naming a root conversation's id, is an Assistant thread other than
    its owner's Main (`main_assistant_room`): the Assistant's own list shows those, and the Threads lists and search
    leave them out before they page."""
    return (
        f"EXISTS (SELECT 1 FROM conversations sa WHERE sa.id={root} AND sa.scope='personal' "
        f"AND sa.room_key='{ASSISTANT_ROOM}' AND sa.id IS NOT (SELECT mn.id FROM conversations mn "
        f"WHERE mn.scope='personal' AND mn.owner_id=sa.owner_id AND mn.room_key='{ASSISTANT_ROOM}' "
        "AND mn.closed_at IS NULL AND mn.deleted_at IS NULL AND mn.archived_at IS NULL ORDER BY mn.created_at, mn.rowid "
        "LIMIT 1))"
    )


def signs_in(c, person):
    """Whether `person` is a human on the roster who may sign in now (auth.standing)."""
    from .auth import standing

    human = H.human(c, H.actor_id(person)) if H.is_human(person) else None
    return bool(human) and not standing(c, human["id"])


def assistant_turn_person(c, message, bot):
    """The person whose own message to `bot` this is in their Assistant room or a sub-thread of it, while they may sign
    in, else "": the one rule for whose rights the Assistant's turn works with (auth.assistant_principal), whom its
    claim and replies are read as (task_privacy.assistant_room_actor) and what its run reads (run_scope). Their own
    message is one they sent by hand or with their personal token (OWN_VIA); one written for them is not."""
    message = dict(message or {})
    refs = H._json(message.get("refs"), {}) or {}
    if (
        not isinstance(refs, dict)
        or refs.get("assistant") is not True
        or refs.get("via") not in OWN_VIA
        or message.get("deleted_at")
        or message.get("recipient_id") != bot
    ):
        return ""
    owner = str((assistant_root(c, message.get("conversation_id")) or {}).get("owner_id") or "")
    return owner if owner == message.get("sender_id") and signs_in(c, owner) else ""


def pinned_person(c, attempt_id):
    """The person a lease was claimed personal for (`pin_call_lease`), or ""."""
    row = c.execute(
        "SELECT json_extract(detail,'$.person') FROM events WHERE action=? AND target=? LIMIT 1",
        (CALL_LEASE, attempt_id),
    ).fetchone()
    return str(row[0] or "") if row else ""


def run_scope(c, attempt_id):
    """What a run of the shared Assistant reads of private tasks, as (kind, value). "person": everything that person reads,
    by their own rule, in their own room or a sub-thread of it (their own chat with it). "task": its own routine turn
    task alone, the one filed for a person's message routine. "gone": nothing at all, its person may no longer sign in
    (auth.standing). "": no person, so no private task; a call's turn is one, except the Assistant's voice session in a
    call in the person's own room, pinned to them at its claim (`pin_call_lease`, `call_person`). Kept for the read (read_cache)."""
    return read_cache.value(c, ("run_scope", attempt_id), lambda: _run_scope(c, attempt_id), True)


def _run_scope(c, attempt_id):
    def kept(person, scope):
        # Only while that person may sign in (auth.standing): a run for someone gone reads nothing.
        return scope if signs_in(c, person) else ("gone", "")

    row = c.execute(
        "SELECT a.task_id,a.job_id,m.conversation_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
        "JOIN messages m ON m.id=j.message_id WHERE a.id=?",
        (attempt_id,),
    ).fetchone()
    if not row:
        return ("", "")
    if pinned := pinned_person(c, attempt_id):
        # A voice session claimed for a person's private call: nothing at all while that person may not sign in, then
        # them only while the call still qualifies for them.
        scope = kept(pinned, ("person", pinned))
        if scope[0] == "gone" or call_person(c, row["job_id"]) == pinned:
            return scope
    task = H.task(c, row["task_id"]) if row["task_id"] else None
    if task and task["owner_id"] == H.assistant_actor(c) and H.task_private(c, task):
        # The turn it was woken for. An earlier turn named the Assistant itself as requester: its person is the one the
        # routine run that filed it works for, by the version that run ran (`_routine_person`). None found: nothing.
        filed_for = task["requester_id"] if H.is_human(task["requester_id"]) else _routine_person(c, task)
        return kept(filed_for, ("task", task["id"]))
    # Any turn in the person's own open Assistant room or a sub-thread of it, whoever woke it (assistant_root): not their
    # chat with another bot.
    room = assistant_root(c, row["conversation_id"])
    if not room:
        return ("", "")
    person = str(room.get("owner_id") or "")
    return kept(person, ("person", person)) if H.is_human(person) else ("", "")


def _routine_person(c, task):
    """The person a routine turn was filed for, from its stored wake (refs.automation_run, the run that filed it) and the
    version that run ran, never the routine as it is now: that version's owner when a person, else the one person
    whose email is the inbox it starts on; "" when it names none or more than one, or the run or its version is gone."""
    wake = c.execute(
        "SELECT json_extract(refs,'$.automation_run') FROM messages WHERE conversation_id=? "
        "AND json_extract(refs,'$.automation_run') IS NOT NULL ORDER BY created_at,id LIMIT 1",
        (task.get("conversation_id"),),
    ).fetchone()
    row = (
        c.execute(
            "SELECT v.flow FROM automation_runs r "
            "JOIN automation_versions v ON v.automation_id=r.automation_id AND v.n=r.version WHERE r.id=?",
            (wake[0],),
        ).fetchone()
        if wake and wake[0]
        else None
    )
    try:
        flow = (json.loads(row["flow"] or "{}") or {}) if row else {}
    except ValueError:
        return ""
    if not isinstance(flow, dict):
        return ""
    owner = str(flow.get("owner") or "")
    if owner.startswith("person:"):
        return H.human_actor(owner.split(":", 1)[1])
    trigger = flow.get("trigger") or {}
    inbox = str(trigger.get("inbox") or "").strip().lower() if isinstance(trigger, dict) else ""
    found = c.execute("SELECT id FROM humans WHERE lower(email)=?", (inbox,)).fetchall() if inbox else []
    return H.human_actor(found[0]["id"]) if len(found) == 1 else ""


def scoped_wake(c, auth, attempt):
    """A claim of the shared Assistant's run as that run may read it: the other active tasks its wake lists to reconcile
    with (refs.reconcile.active, stored when the task was filed) only as far as the run reads them by its whole task
    rule (auth.task: its scope, rooms.run_scope, and the Assistant's bot activity access), in every copy of a message the
    claim carries, including both history pages, at the claim and at its replay. The stored messages
    stay as they are: what the run may read of them is decided as it reads (task_privacy). Changed in place; returns
    it."""
    from .auth import Identity

    shared = H.assistant_actor(c)
    if not isinstance(attempt, dict) or "bot:" + str(attempt.get("bot") or "") != shared:
        return attempt
    reader = Identity(shared, "bot", attempt_id=str(attempt.get("id") or ""))

    def readable(task_id):
        try:
            auth.task(c, reader, task_id)
            return True
        except Problem:
            return False

    def scoped(message):
        refs = message.get("refs")
        if isinstance(refs, str):
            refs = H._json(refs, {})
        reconcile = refs.get("reconcile") if isinstance(refs, dict) else None
        if not (isinstance(refs, dict) and isinstance(reconcile, dict) and isinstance(reconcile.get("active"), list)):
            return message
        kept = [i for i in reconcile["active"] if isinstance(i, dict) and readable(str(i.get("id") or ""))]
        if len(kept) == len(reconcile["active"]):
            return message
        refs = {k: v for k, v in refs.items() if k != "reconcile"}
        if kept:
            refs["reconcile"] = {**reconcile, "active": kept}
        shown = {**message, "refs": refs}
        if "refs_json" in message:
            shown["refs_json"] = json.dumps(refs)
        return shown

    if isinstance(attempt.get("message"), dict):
        attempt["message"] = scoped(attempt["message"])
    for key in ("history", "moved_history"):
        if isinstance(attempt.get(key), list):
            attempt[key] = [scoped(m) if isinstance(m, dict) else m for m in attempt[key]]
    return attempt


def personal_attempt(c, assistant_bot, attempt_id):
    """`personal_run` for a run by its id, or a lease claimed personal (`pin_call_lease`), for its whole life
    (backend/github_app.py token)."""
    if pinned_person(c, attempt_id):
        return True
    row = c.execute(
        "SELECT a.bot_id,a.task_id,m.conversation_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
        "JOIN messages m ON m.id=j.message_id WHERE a.id=?",
        (attempt_id,),
    ).fetchone()
    return bool(row) and personal_run(
        c,
        assistant_bot,
        row["bot_id"],
        H.conversation(c, row["conversation_id"]),
        H.task(c, row["task_id"]) if row["task_id"] else None,
    )


def session_config(conversation, bot, config):
    """The config a turn is handed. Every runner reads `session` from the turn it is handed."""
    return config


def roster(c, shared=False):
    return read_cache.value(c, ("roster",), lambda: _roster(c), shared)


def _roster(c):
    row = read_cache.metadata(c, "people")
    return P.load(json.loads(row[0])) if row else P.load({"people": H.humans(c)})


def entries(c, shared=False):
    return read_cache.value(c, ("room_entries",), lambda: _entries(c), shared)


def _entries(c):
    result = {}
    slugs = {row["id"]: row["slug"] for row in c.execute("SELECT id,slug FROM bots")}
    for row in read_cache.configs(c):
        config = json.loads(row["config"] or "{}")
        config.update(
            {
                "description": row["description"] or "",
                "reports_to": row["reports_to"],
                "repo": row["repo"] or ("emp-" + slugs.get(row["bot"], row["bot"])),
            }
        )
        if row["thread_mode"]:
            config["thread_mode"] = row["thread_mode"]
        if row["owner_ids"] is not None:
            config["owner_ids"] = json.loads(row["owner_ids"])
        result[row["bot"]] = config
    return result


def thread_mode(c, bot, row=None):
    """The main assistant is structurally personal; CPO is shared before registry republish.
    `row` is the bot's bot_config row when the caller has read it already."""
    if bot == "assistant":
        return PERSONAL
    row = (
        row
        or c.execute(
            f"SELECT bc.thread_mode,{BS.CONFIG} AS config FROM bot_config bc {BS.JOIN} WHERE bc.bot=?", (bot,)
        ).fetchone()
    )
    config = json.loads(row["config"] or "{}") if row else {}
    value = str((row["thread_mode"] if row else None) or config.get("thread_mode") or "").strip().lower()
    if value in (PERSONAL, SHARED):
        return value
    return SHARED if bot == "cpo" else PERSONAL


def shared_member_ids(c, auth, bot):
    """The bot's explicit/primary users plus the company owner, of whom only those who may read
    the bot: a shared room is its activity (docs/permissions.md)."""
    people, configs = roster(c), entries(c)
    members = {p["id"] for p in P.primary_users(bot, people, configs)}
    stored = c.execute("SELECT access FROM bot_config WHERE bot=?", (bot,)).fetchone()
    if stored and not A.document(stored["access"])["read"]["everyone"]:
        members = {pid for pid in members if auth.person_can(c, "human:" + pid, bot, "read")}
    owner_email = auth.owner_email
    owner = next((p for p in people["people"] if str(p.get("email") or "").lower() == owner_email), None)
    if owner:
        members.add(owner["id"])
    return members


def shared_member(c, auth, actor, bot):
    return bot in shared_member_bots(c, auth, actor, [bot])


def shared_member_bots(c, auth, actor, slugs):
    """The slugs in `slugs` whose shared room `actor` is a member of: `shared_member_ids` answered for
    `actor` alone, for every bot at once. The roster and configs are read once (not per bot), the access rows
    in one statement, and the read check runs only for `actor`, only where the bot's read is not open to everyone."""
    slugs = list(dict.fromkeys(slugs))
    if not slugs or not str(actor).startswith("human:"):
        return set()
    actor_id = H.actor_id(actor)
    # Read only below: the snapshot's own roster and configurations, never copied (read_cache.value).
    people, configs = roster(c, shared=True), entries(c, shared=True)
    owner_email = auth.owner_email
    owner = next((p["id"] for p in people["people"] if str(p.get("email") or "").lower() == owner_email), None)
    stored = {}
    for start in range(0, len(slugs), 500):
        part = slugs[start : start + 500]
        stored.update(
            {
                row["bot"]: row["access"]
                for row in c.execute(
                    "SELECT bot,access FROM bot_config WHERE bot IN (" + ",".join("?" * len(part)) + ")", part
                )
            }
        )
    found, needs_read = set(), []
    for slug in slugs:
        if owner == actor_id:
            found.add(slug)
            continue
        if actor_id not in {p["id"] for p in P.primary_users(slug, people, configs)}:
            continue
        if slug in stored and not A.document(stored[slug])["read"]["everyone"]:
            needs_read.append(slug)
        else:
            found.add(slug)
    if needs_read:
        try:
            who = auth.identity_for_actor(c, "human:" + actor_id)
        except Problem:
            who = None
        if who is not None:
            access = auth.bot_accesses(c, who, needs_read)
            found.update(slug for slug in needs_read if access[slug]["read"])
    return found


def room_bot(conversation):
    room = str(conversation.get("room_key") or "")
    if conversation.get("scope") == SHARED and room:
        return room.split(":", 1)[0]
    return next((H.actor_id(p) for p in conversation.get("participants", []) if str(p).startswith("bot:")), None)


def personal_room(c, human_actor, bot="assistant", subject="Private control room"):
    # Once a bot's chats have moved, a person's chat with it is the bot's Home (backend/bot_home_merge.py). The Assistant's
    # rooms stay as they are: home_for_chat names no Home for them.
    from . import bot_home_merge

    home = bot_home_merge.home_for_chat(c, human_actor, bot)
    if home:
        return H.conversation(c, home)
    if bot == ASSISTANT_ROOM:
        main = main_assistant_room(c, human_actor)
        if main:
            return main
    else:
        row = c.execute(
            "SELECT id FROM conversations WHERE scope='personal' AND owner_id=? AND room_key=? "
            "AND closed_at IS NULL ORDER BY COALESCE(last_message_at,created_at) DESC LIMIT 1",
            (human_actor, bot),
        ).fetchone()
        if row:
            return H.conversation(c, row["id"])

    # Adopt an open legacy pair instead of splitting the same person's history: never an archived or deleted one (an
    # archived Assistant thread is not Main).
    pair = {human_actor, "bot:" + bot}
    for candidate in H.conversations_for(c, human_actor, limit=500):
        if (
            candidate["kind"] == "chat"
            and not candidate.get("task_id")
            and not candidate["closed_at"]
            and not candidate.get("archived_at")
            and not candidate.get("deleted_at")
            and set(candidate["participants"]) == pair
        ):
            c.execute(
                "UPDATE conversations SET scope='personal',audience='personal',owner_id=?,room_key=? WHERE id=?",
                (human_actor, bot, candidate["id"]),
            )
            return H.conversation(c, candidate["id"])
    # A person's own room opens even while the bot is paused: their message waits for it (hubdb.say).
    return H.open_conversation(
        c,
        human_actor,
        [human_actor, "bot:" + bot],
        kind="chat",
        subject=subject,
        scope=PERSONAL,
        owner_actor=human_actor,
        room_key=bot,
        allow_held=H.is_human(human_actor),
    )


def sync_shared_room(c, auth, bot, actor=None, create=False):
    members = shared_member_ids(c, auth, bot)
    if actor and str(actor).startswith("human:"):
        if H.actor_id(actor) not in members:
            raise Problem("forbidden", "You are not a member of this shared bot room", 403)
    participants = ["bot:" + bot] + ["human:" + pid for pid in sorted(members)]
    row = c.execute(
        "SELECT id,participants FROM conversations WHERE scope='shared' AND room_key=? "
        "AND closed_at IS NULL ORDER BY COALESCE(last_message_at,created_at) DESC LIMIT 1",
        (bot,),
    ).fetchone()
    if row:
        if json.loads(row["participants"] or "[]") != participants:
            c.execute("UPDATE conversations SET participants=? WHERE id=?", (encode(participants), row["id"]))
            H.event(c, H.TICO_ACTOR, "conversation.members_synced", row["id"], {"participants": participants})
        return H.conversation(c, row["id"])
    if not create:
        return None

    # Old CPO chats were private pairs. Archive them intact; never merge private human
    # context into the new group room.
    for old in c.execute(
        "SELECT id,participants FROM conversations WHERE kind='chat' AND task_id IS NULL "
        "AND closed_at IS NULL AND coalesce(scope,'direct')!='shared'"
    ).fetchall():
        old_participants = json.loads(old["participants"] or "[]")
        humans = [p for p in old_participants if str(p).startswith("human:")]
        if "bot:" + bot in old_participants and len(old_participants) == 2 and len(humans) == 1:
            # Preserve the original pair as that person's private archive. Giving each
            # legacy archive its own room key avoids colliding with their active room.
            c.execute(
                "UPDATE conversations SET scope='personal',audience='personal',owner_id=?,room_key=?,closed_at=? WHERE id=?",
                (humans[0], f"{bot}:legacy:{old['id']}", H.now(), old["id"]),
            )
            H.event(c, H.TICO_ACTOR, "conversation.archived_for_shared_room", old["id"], {"bot": bot})
    opener = actor or next((p for p in participants if p.startswith("human:")), H.TICO_ACTOR)
    return H.open_conversation(
        c,
        opener,
        participants,
        kind="chat",
        subject=(H.bot(c, bot) or {}).get("display_name", bot) + " shared room",
        scope=SHARED,
        room_key=bot,
        allow_held=H.is_human(opener),
    )


def chat_room(c, auth, who, bot, subject=None):
    from .shared_bots import route

    bot = H.actor_id(route(c, who.actor, "bot:" + bot))
    mode = thread_mode(c, bot)
    # Someone who is not a member of the shared room (a person who may write to the bot but is
    # not one of the people it works for) talks to it in a room of their own.
    if mode == SHARED and shared_member(c, auth, who.actor, bot):
        room = sync_shared_room(c, auth, bot, actor=who.actor, create=True)
    else:
        title = (
            "Private " + auth.settings.assistant_name + " control room"
            if bot == "assistant"
            else ("Chat with " + ((H.bot(c, bot) or {}).get("display_name") or bot))
        )
        room = personal_room(c, who.actor, bot, subject or title)
        if room["subject"] == "Private " + auth.settings.assistant_name + " control room" and bot != "assistant":
            c.execute("UPDATE conversations SET subject=? WHERE id=?", (subject or title, room["id"]))
        if subject and room["subject"] in (title, "Private " + auth.settings.assistant_name + " control room"):
            c.execute("UPDATE conversations SET subject=? WHERE id=?", (subject, room["id"]))
    return H.conversation(c, room["id"])


def work_room(c, auth, bot, requester):
    """The chat room a bot's task and routine work should appear in.

    Shared bots use the shared room. Personal bots use the requester's room when a
    person filed the task, otherwise the operator's room (scheduled runs, bot-to-bot).
    """
    if thread_mode(c, bot) == SHARED and not (
        str(requester).startswith("human:") and not shared_member(c, auth, requester, bot)
    ):
        actor = requester if str(requester).startswith("human:") else None
        return sync_shared_room(c, auth, bot, actor=actor, create=True)
    human = requester if str(requester).startswith("human:") else None
    if not human:
        row = c.execute("SELECT owner_id FROM bot_config WHERE bot=?", (bot,)).fetchone()
        if row and row["owner_id"] and H.human(c, row["owner_id"]):
            human = "human:" + row["owner_id"]
    if not human:
        owner = auth.owner_id(c)
        if owner:
            human = "human:" + owner
    if not human:
        return None
    subject = (
        ("Private " + auth.settings.assistant_name + " control room")
        if bot == "assistant"
        else ("Chat with " + ((H.bot(c, bot) or {}).get("display_name") or bot))
    )
    return personal_room(c, human, bot, subject)


def task_conversation_id(c, auth, owner, requester):
    """Conversation id for a new task: the bot's chat room, or None to open a task thread. The Assistant's task always
    opens its own: its chat rooms are each person's own."""
    if not str(owner).startswith("bot:") or owner == H.assistant_actor(c):
        return None
    try:
        room = work_room(c, auth, H.actor_id(owner), requester)
    except H.Refused:
        return None
    # A Home is never a task's conversation (backend/bot_home_merge.py): the task opens its own thread there.
    if not room or room.get("audience") == "home":
        return None
    return room["id"]


def archive_personal_room(c, actor, bot="assistant"):
    row = c.execute(
        "SELECT id FROM conversations WHERE scope='personal' AND owner_id=? AND room_key=? "
        "AND closed_at IS NULL ORDER BY COALESCE(last_message_at,created_at) DESC LIMIT 1",
        (actor, bot),
    ).fetchone()
    if not row:
        return None
    room = H.conversation(c, row["id"])
    active = c.execute(
        "SELECT 1 FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id "
        "WHERE m.conversation_id=? AND a.state IN ('leased','running') AND a.lease_until>?",
        (room["id"], H.now()),
    ).fetchone()
    if active:
        raise Problem("busy", "Wait for this conversation's current turn to finish", 409)
    c.execute("UPDATE conversations SET closed_at=? WHERE id=?", (H.now(), room["id"]))
    H.event(c, actor, "conversation.archive", room["id"], {"scope": PERSONAL})
    return room


def archive_shared_room(c, actor, bot):
    rows = c.execute(
        "SELECT id FROM conversations WHERE scope='shared' AND room_key=? AND closed_at IS NULL", (bot,)
    ).fetchall()
    for row in rows:
        c.execute("UPDATE conversations SET closed_at=? WHERE id=?", (H.now(), row["id"]))
        H.event(c, actor, "conversation.archive", row["id"], {"scope": SHARED, "bot": bot})
    return len(rows)
