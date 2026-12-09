# pyright: strict
"""Severity (rule 8): what a refused write weighs, and the quarantine it can lead to.

`classify` and its helpers read a write for secrets, other repositories and paths outside the hub; `_escalate`
counts refusals and files the review task or quarantines the bot; the `quarantine_*` reads say why a bot is held,
how it resumes and what its builder is told, and `lift_cooled_quarantines` ends holds whose cooldown is over.

Split out of hubdb.py, which re-exports every name here, so `H.quarantine` and `from .hubdb import ...` callers are
unchanged. This module imports nothing from hubdb at load, so hubdb can import it; it reaches hubdb's names (its own
moved ones too) through `_H()` when it runs, so a test that patches `H.event` patches every caller.
"""

import re
from typing import Any, cast

from . import hubdb_core
from .hubdb_core import TICO_ACTOR

_core: Any = hubdb_core  # its actor helpers are untyped: bound as Any, as strict modules read them
actor_id = _core.actor_id
bot_actor = _core.bot_actor
human_actor = _core.human_actor
is_bot = _core.is_bot
is_human = _core.is_human


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "SECRETS_PATH",
    "OTHER_REPO",
    "known_repos",
    "own_repos",
    "names_other_repo",
    "other_repo_named",
    "SENSITIVE_WORDS",
    "classify",
    "path_mentioned",
    "escape_found",
    "ESCAPE_PREVIEW_MAX",
    "escape_preview",
    "QUARANTINE_SCOPES_SQL",
    "_escalate",
    "_review_exists",
    "_review_task",
    "QUARANTINE_COOLDOWN_S",
    "COUNT_QUARANTINE",
    "quarantine_hold",
    "quarantine_reason",
    "quarantine_is_escape",
    "released_how",
    "LEGACY_ESCAPE",
    "quarantine_review",
    "quarantine_resumes",
    "quarantine_words",
    "builder_notice",
    "COOLED_BOTS_SQL",
    "lift_cooled_quarantines",
    "quarantine",
    "QUARANTINE_LIFTED",
    "quarantine_lifted_note",
]


def _H() -> Any:
    from . import hubdb

    return hubdb


SECRETS_PATH = re.compile(r"(^|[\s\"'(/])secrets/", re.I)


OTHER_REPO = re.compile(
    r"\b(?:emp|bot)-[a-z0-9-]+/", re.I
)  # a bot's repository: bot-<slug>, or emp-<slug> for an older bot


def known_repos(conn: Any):
    """The repository folder names this hub knows: `bot-<slug>` for every bot, and each name a bot's record gives."""
    H = _H()
    names = {"bot-" + str(row["slug"]).lower() for row in H._rows(conn.execute("SELECT slug FROM bots"))}
    for row in H._rows(conn.execute("SELECT repo FROM bot_config WHERE repo IS NOT NULL AND repo != ''")):
        names.add(str(row["repo"]).rstrip("/").rsplit("/", 1)[-1].lower())
    return names


def own_repos(conn: Any, actor: Any) -> tuple[str, ...]:
    """The repository a bot runs in, including its original when it is a branch."""
    H = _H()
    if not is_bot(actor) or not H._has_table(conn, "bot_config"):
        return ()
    from .shared_bots import declared, follow  # pyright: ignore[reportUnknownVariableType]

    slug = actor_id(actor)
    config: dict[str, Any] = cast(Any, follow)(conn, slug, cast(Any, declared)(conn, slug))
    row = H._one(conn, "SELECT repo FROM bot_config WHERE bot=?", (slug,))
    repo = config.get("repo") or (row["repo"] if row else "") or "emp-" + (config.get("name") or slug)
    return (str(repo).rstrip("/").rsplit("/", 1)[-1].removesuffix(".git").lower(),)


def names_other_repo(text: Any, actor: Any, conn: Any = None):
    """Whether `text` names another bot's repository folder (`other_repo_named`)."""
    H = _H()
    return bool(H.other_repo_named(text, actor, conn))


def other_repo_named(text: Any, actor: Any, conn: Any = None):
    """The first other bot's repository folder `text` names, or "". `emp-<anything>/` always counts (the older prefix). A
    `bot-<name>/` counts only when it is a real bot's folder (known bots and their recorded repositories), so ordinary
    words such as "bot-driven/" are not an escape; with no `conn` to look them up, only the `emp-` form is checked."""
    H = _H()
    mine = (f"emp-{actor_id(actor)}/", f"bot-{actor_id(actor)}/") if actor else ()
    if conn is not None:
        mine += tuple(repo + "/" for repo in H.own_repos(conn, actor))
    known = None
    for match in H.OTHER_REPO.finditer(str(text or "")):
        name = match.group(0).lower()
        if name in mine:
            continue
        if name.startswith("emp-"):
            return match.group(0)
        if conn is not None:
            known = H.known_repos(conn) if known is None else known
            if name[:-1] in known:
                return match.group(0)
    return ""


SENSITIVE_WORDS = re.compile(
    r"\b(spend|spending|invoice|payment|pay|card|refund|budget|wire|charge|"
    r"send|email|mailbox|inbox|access|credential|credentials|token|password|api[_ -]?key)\b",
    re.I,
)


def classify(
    text: Any, kind: Any = None, to_actor: Any = None, where: Any = "item", actor: Any = None, conn: Any = None
):
    """The severity rule 8 counts by, read off the thing that was refused.

    `sensitive` money, an outbound send, an access change, or a human's inbox.
    `normal`   everything else.

    `escape` is no longer read off words: text that names a `secrets/` path or another bot's
    folder reaches nothing, so it is written as it is (`path_mentioned` records it). `actor` and
    `conn` are kept so callers need not change; `where` is "item" or "message".
    """
    H = _H()
    body = str(text or "")
    if kind in ("send", "spend"):
        return "sensitive"
    if is_human(to_actor) and H.SENSITIVE_WORDS.search(body):
        return "sensitive"
    if H.SENSITIVE_WORDS.search(body) and kind in ("publish", "merge"):
        return "sensitive"
    return "normal"


def path_mentioned(conn: Any, actor: Any, what: Any, text: Any, task_id: Any = None):
    """A bot's words that name a `secrets/` path or another bot's folder are kept as written:
    naming a path opens nothing, and refusing it cost bots their turns and quarantined them.
    The mention is recorded (`path.mentioned`) for whoever reviews the bot. What was found, or ""."""
    H = _H()
    if not is_bot(actor):
        return ""
    found = H.escape_found(text, actor, conn)
    if found:
        # The task id a bot's ref names: a list is its first task (_task_ref), so it binds into the event as a string.
        H.event(
            conn,
            actor,
            "path.mentioned",
            H._task_ref(task_id) or "",
            {"what": what} if H.PRIVATE_WRITE.get() else {"what": what, "found": found},
        )
    return found


def escape_found(text: Any, actor: Any = None, conn: Any = None):
    """What made `text` an escape: `secrets/`, or the other bot's folder it names."""
    H = _H()
    if H.SECRETS_PATH.search(str(text or "")):
        return "secrets/"
    return H.other_repo_named(text, actor, conn)


ESCAPE_PREVIEW_MAX = 400


def escape_preview(text: Any):
    """The refused words as a reviewer may see them: credential-shaped values masked, at most ESCAPE_PREVIEW_MAX."""
    H = _H()
    from .diagnostics import LONG, SECRET_FIELD, SECRETS, _looks_secret  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]

    out = str(text or "")
    for pattern, label in SECRETS:
        out = pattern.sub(label, out)
    out = SECRET_FIELD.sub(lambda m: m.group(1) + "[hidden]", out)
    out = LONG.sub(lambda m: "[hidden]" if _looks_secret(m.group(0)) else m.group(0), out)
    out = out.strip()
    return out if len(out) <= H.ESCAPE_PREVIEW_MAX else out[: H.ESCAPE_PREVIEW_MAX - 1] + "…"


# The bot's task and chat holds open now or released since a time, one row each (backend/migrations, holds_bot_kind).
QUARANTINE_SCOPES_SQL = (
    "SELECT holdable_type,holdable_id,max(released_at) AS released_at,max(released_at IS NULL) AS held FROM holds "
    "WHERE kind='quarantine' AND holdable_type IN ('task','conversation') AND bot_id=? "
    "AND (released_at IS NULL OR released_at>=?) GROUP BY holdable_type,holdable_id"
)


def _escalate(conn: Any, actor: Any, rule: Any, detail: Any, severity: Any, ts: Any, context: Any = None):
    """Rule 8: count the day's refusals, open review tasks, quarantine when it is bad enough."""
    H = _H()
    if not is_bot(actor):
        return
    # Capacity waiting is legitimate, and must never feed review, repeats or the daily backstop.
    # A writing correction ("start the title with a verb") is fixed by retrying, not a sign the bot
    # is reaching where it should not: it neither counts nor quarantines. A bot was quarantined by
    # ten refusals, three of them lint on one task title.
    # A move the one task engine refused (backend/task_engine.py, every rule starts `task_`) says what to send
    # instead: a newer version, a reason, a requirement still missing. It is a correction too.
    if rule in ("lint", "queue_full", "label", "not-found", "not_found") or str(rule).startswith(("task_", "reach_")):
        return
    slug = actor_id(actor)
    day = ts[:10]
    # Counted since the day began or the last quarantine lifted, whichever is later.
    lifted = H._one(
        conn,
        "SELECT max(created_at) AS created_at FROM events WHERE action='quarantine.lifted' AND target=?",
        (bot_actor(slug),),
    )
    since = max(day, cast("dict[str, Any]", lifted or {}).get("created_at") or "")
    from . import task_quarantine

    held, released = cast("set[Any]", set()), cast("dict[Any, Any]", {})
    for hold in conn.execute(H.QUARANTINE_SCOPES_SQL, (slug, since)):
        scope = cast(Any, task_quarantine).scope(hold)
        if hold["held"]:
            held.add(scope)
        elif hold["released_at"]:
            released[scope] = hold["released_at"]
    counted, total, calls, again, scopes = (
        cast("list[Any]", []),
        0,
        cast("set[Any]", set()),
        False,
        cast("set[Any]", set()),
    )
    for refused in H._rows(
        conn.execute(
            "SELECT rule, detail, created_at FROM refusals WHERE actor=? AND created_at>=? "
            "AND rule NOT IN ('lint','queue_full','label','not-found','not_found') "
            "AND substr(rule, 1, 5) != 'task_' AND substr(rule, 1, 6) != 'reach_' "
            "ORDER BY created_at, id",
            (actor, since),
        )
    ):
        facts: dict[str, Any] = H._json(refused["detail"], {}) or {}
        scope = facts.get("scope")
        # A scope's own hold contains its refusals, so its loop cannot stop unrelated work.
        if scope in held or scope in released and refused["created_at"] < released[scope]:
            continue
        # Attribution does not change whether the same refused action was retried.
        key = H._dump({k: v for k, v in facts.items() if k != "scope"})
        # Every source matters even when several refusals count as one bulk try.
        scopes.add(scope)
        if call := facts.get("bulk"):
            # One bulk change counts once, by its first counted refusal: a single call over 50 tasks the bot may not
            # change is one refused try, not 50. Its words count as a repeat of the same refusal made one by one.
            if call in calls:
                again = again or call == H.BULK_CALL.get()
                continue
            calls.add(call)
            key = H._dump({k: v for k, v in facts.items() if k not in ("bulk", "scope")})
        total += 1
        # The target bot is paused, quarantined or planned: the sender broke nothing, and the same words come
        # back every time, so it opens no review and is no repeat. It still counts toward the day's backstop.
        if refused["rule"] != "target_inactive":
            counted.append((refused["rule"], key))
    if again:
        # This bulk change's first refusal already counted, reviewed and quarantined as need be.
        return
    count, distinct = len(counted), len(set(counted))

    def contain(reason: Any, refusal: Any) -> None:
        if len(scopes) == 1 and None not in scopes:
            cast(Any, task_quarantine).hold(conn, slug, next(iter(scopes)), reason, refusal)
        else:
            H.quarantine(conn, slug, reason, refusal=refusal)

    if rule == "target_inactive":
        # A sender retrying it in a loop still meets the day's backstop.
        if total >= H.QUARANTINE_TOTAL_AT:
            contain(f"{total} refusals today", {"rule": rule, "detail": H._clip(detail)})
        return
    # Only a refusal the bot has already had (same rule, same words) counts toward the quarantine: retrying a
    # refused action is what the limit stops. A first try at something new that is refused is recorded, not counted.
    repeats = count - distinct
    said = H._clip(detail)
    reviewer = bot_actor(H.REVIEW_OWNER if slug == H.FLEET_MAINTAINER else H.FLEET_MAINTAINER)
    if slug == H.FLEET_MAINTAINER and cast("dict[str, Any]", H.bot(conn, H.REVIEW_OWNER) or {}).get("state") in (
        None,
        "planned",
        "archived",
    ):
        # A company without an assistant has nobody to review Agent Ops: a person does.
        reviewer = human_actor(H.default_human(conn))
    # By the name people know it by, not its id (Initech, Nov 11: "Review 01a1cb0d-…'s refused writes").
    found: dict[str, Any] = H.bot(conn, slug) or {}
    name = found.get("display_name") or found.get("slug") or slug
    if count >= H.REVIEW_AT and not H._review_exists(conn, f"Review {name}'s refused writes", day):
        H._review_task(
            conn,
            reviewer,
            f"Review {name}'s refused writes",
            f"{count} writes from {name} were turned down today. "
            f"The last one broke the {rule} rule: {said}. "
            f"Read its refusals and decide whether its playbook or its reach needs a change.",
            origin=actor,
            # A person reviews only Agent Ops (no assistant to do it), and Agent Ops asks them about itself.
            why=f"{count} of my writes were turned down today.",
        )
    # Refusals are diagnostics for the bot, not decisions for the human.
    # Keep the audit, internal repeated-failure review, and quarantine enforcement.
    stopped = {"rule": rule, "detail": said}  # what the bot is told when it is back (quarantine_lifted_note)
    if repeats >= H.QUARANTINE_AT:
        contain(f"{repeats} repeated refusals today", stopped)
    elif total >= H.QUARANTINE_TOTAL_AT:
        # The backstop: refusals that each name a new target are no repeats, but this many still mean a loop.
        contain(f"{total} refusals today", stopped)


def _review_exists(conn: Any, title: Any, day: Any):
    return (
        conn.execute(
            "SELECT 1 FROM tasks WHERE title=? AND requester_id=? AND substr(created_at,1,10)=?",
            (title, TICO_ACTOR, day),
        ).fetchone()
        is not None
    )


def _review_task(conn: Any, owner: Any, title: Any, body: Any, origin: Any = None, why: Any = None):
    H = _H()
    try:
        if is_human(owner):
            # A person's review is Agent Ops' question to them on their task (backend/person_asks.py): in their Needs
            # you. No bot holds it: the bot it reviews is Agent Ops itself, with no assistant to review it.
            from . import person_asks

            row = person_asks.ask(
                conn,
                TICO_ACTOR,
                owner,
                title,
                body,
                "Does my playbook or reach need a change?",
                why or body.split(". ")[0].rstrip(".") + ".",
                asker=person_asks.agent_ops(),
            )
        else:
            # lint=False: a review reads as written; the shape rule is for asks bots write.
            row = H.task_create(conn, TICO_ACTOR, title, body, owner, lint=False)
        if origin and is_bot(origin):
            H.event(conn, TICO_ACTOR, "task.origin", row["id"], {"bot": origin})
    except H.Refused:
        pass  # a live duplicate is the once-a-day guard doing its job


QUARANTINE_COOLDOWN_S = 3600


COUNT_QUARANTINE = re.compile(r"\d+ (?:refused writes|repeated refusals|refusals) today")  # the first: before #287


# A quarantine is a hold (backend/holds.py, kind `quarantine`): on the bot, or on one of its tasks or chats
# (backend/task_quarantine.py). The hold keeps its reason, its cooldown (until_at) and its history; bots.state stays
# the switch every reader checks, `quarantined` while a bot-wide hold is open (holds.put and holds.release set it).
def quarantine_hold(conn: Any, slug: Any):
    """The bot's open bot-wide quarantine hold, or None. Its reason, its details' `review` and `refusal`, and its
    until_at: an automatic quarantine lifts itself then."""
    from . import holds

    return holds.get(conn, holds.QUARANTINE, "bot", actor_id(slug))


def quarantine_reason(conn: Any, slug: Any) -> Any:
    H = _H()
    return cast("dict[str, Any]", H.quarantine_hold(conn, slug) or {}).get("reason") or ""


def quarantine_is_escape(conn: Any, slug: Any):
    """Escapes and manual stops may only be cleared early by a person."""
    H = _H()
    hold = cast("dict[str, Any]", H.quarantine_hold(conn, slug) or {})
    return not H.COUNT_QUARANTINE.fullmatch(hold.get("reason") or "")


def released_how(actor: Any):
    """How a quarantine this actor lifted ended (holds.released_how): Tico's own cooldown, a person, or Agent Ops."""
    return "expired" if actor == TICO_ACTOR else "person" if is_human(actor) else "botops"


# A quarantine recorded before its refusal was kept: "escape: the task note reaches outside the hub: <words>".
LEGACY_ESCAPE = re.compile(r"escape: the (.+?) (?:payload )?reaches outside the hub: (.*)", re.S)


def quarantine_review(conn: Any, slug: Any) -> Any:
    """What a person resuming an escape quarantine reads: what was being written (`what`), what the check
    matched (`found`), the refused words with credential values masked (`preview`) and the task (`task`)."""
    H = _H()
    hold: dict[str, Any] = H.quarantine_hold(conn, slug) or {}
    review = cast("dict[str, Any]", H._json(hold.get("details"), {}) or {}).get("review")
    if review:
        return review
    old = H.LEGACY_ESCAPE.fullmatch(hold.get("reason") or "")
    if not old:
        return None
    return {
        "what": old.group(1),
        "found": H.escape_found(old.group(2), bot_actor(slug), conn),
        "preview": H.escape_preview(old.group(2)),
        "task": None,
    }


def quarantine_resumes(conn: Any, slug: Any) -> dict[str, Any]:
    """Since when a bot is quarantined, whether it lifts by itself (a refusal count), and when (`resumes_at`)."""
    H = _H()
    hold: dict[str, Any] = H.quarantine_hold(conn, slug) or {}
    until = hold.get("until_at")
    # A cooldown's hold began its hour before it ends (its updated_at is a moment after: holds.put's own clock).
    since = H.shift(until, seconds=-H.QUARANTINE_COOLDOWN_S) if until else hold.get("updated_at")
    return {"since": since, "auto": bool(until), "resumes_at": until}


def quarantine_words(conn: Any, slug: Any, manages: Any = False):
    """Why a bot is quarantined, as Health, its page and holds.words say it. A reader who `manages` the bot also
    reads what the safety check stopped, or the refused write."""
    H = _H()
    timing = H.quarantine_resumes(conn, slug)
    if H.quarantine_is_escape(conn, slug):
        until = H.parse_ts(timing.get("resumes_at"))
        text = (
            f"Quarantined for review until {until.strftime('%Y-%m-%d %H:%M UTC')}."
            if until
            else "Quarantined until a person clears it."
        )
        review = H.quarantine_review(conn, slug) if manages else None
        if review and review.get("found"):
            found = review["found"]
            found = "a secrets/ path" if found == "secrets/" else f"another bot's folder ({found})"
            what = review.get("what") or "write"
            article = "an" if what[0].lower() in "aeiou" else "a"
            text += f" The safety check stopped {article} {what} that named {found}. It matched text only; nothing was sent or changed."
        return text
    # The date too, so a cooldown crossing midnight has an unambiguous UTC deadline.
    at = H.parse_ts(timing["resumes_at"])
    text = (
        f"Quarantined for repeated refused writes (rule 8; {H.quarantine_reason(conn, slug)}): resumes by itself "
        f"{at.strftime('at %Y-%m-%d %H:%M UTC') if at else 'after its cooldown'}; a person who manages it can clear it sooner."
    )
    refused: dict[str, Any] = (
        cast(
            "dict[str, Any]",
            H._json(cast("dict[str, Any]", H.quarantine_hold(conn, slug) or {}).get("details"), {}) or {},
        ).get("refusal")
        or {}
    )
    if manages and refused.get("rule") and refused.get("detail"):
        text += f" Refused write ({H.escape_preview(refused['rule'])}): {H.escape_preview(refused['detail'])}"
    return text


def builder_notice(timing: Any):
    """A quarantined builder on its task's card (`quarantine_resumes` timing): never the refused words."""
    H = _H()
    if not timing["auto"]:
        return "Builder quarantined: until a person clears it"
    at, since = H.parse_ts(timing["resumes_at"]), H.parse_ts(timing.get("since"))
    if not at:
        return "Builder quarantined: resumes after its cooldown"
    # An overnight cooldown must not look like an earlier time on the same day.
    dated = since is not None and since.date() != at.date()
    return "Builder quarantined: resumes " + at.strftime(("%Y-%m-%d " if dated else "") + "%H:%M UTC")


# The bots whose own quarantine's cooldown is over, with their state now (an archived bot's hold just ends).
COOLED_BOTS_SQL = (
    "SELECT h.holdable_id,b.state FROM holds h JOIN bots b ON b.id=h.holdable_id WHERE h.kind='quarantine' "
    "AND h.holdable_type='bot' AND h.released_at IS NULL AND h.until_at<=?"
)


def lift_cooled_quarantines(conn: Any) -> list[Any]:
    """Release every quarantine whose cooldown (its hold's until_at) is over and start its count over: a task's or
    chat's with a notice there, a bot's as the cooldown lifting it (status_set). Runs from the scheduler's tick.
    Returns the bots whose work was let out."""
    H = _H()
    from . import holds
    from . import task_quarantine

    # Older automatic escape holds had no deadline. Manual holds keep their owner's decision.
    for hold in conn.execute(
        "SELECT id,created_at FROM holds INDEXED BY holds_open WHERE kind='quarantine' AND holdable_type='bot' "
        "AND released_at IS NULL AND until_at IS NULL AND created_by_id=? AND reason LIKE 'escape:%'",
        (TICO_ACTOR,),
    ).fetchall():
        conn.execute(
            "UPDATE holds SET until_at=? WHERE id=?",
            (H.shift(hold["created_at"], seconds=H.QUARANTINE_COOLDOWN_S), hold["id"]),
        )
    lifted: list[Any] = cast(Any, task_quarantine).release(conn, TICO_ACTOR, due=True)
    for row in H._rows(conn.execute(H.COOLED_BOTS_SQL, (H.now(),))):
        slug = row["holdable_id"]
        with H.isolated(conn, "lift_cooled_quarantines", slug):
            if row["state"] != "quarantined":  # archived meanwhile: its hold ends, and it stays as it is
                holds.release(conn, holds.QUARANTINE, "bot", slug, actor=TICO_ACTOR, how="expired")
                continue
            H.status_set(conn, TICO_ACTOR, slug, state="active", reason="Quarantine cooldown finished.")
            if slug not in lifted:
                lifted.append(slug)
    return lifted


def quarantine(conn: Any, slug: Any, reason: Any, context: Any = None, refusal: Any = None):
    """Hold the bot's automatic work for an hour. `context` is the refusal that stopped it, for the person who reviews it (`quarantine_review`); `refusal`
    ({rule, detail}) is the last refused write of a refusal-count quarantine, for the bot when it is back."""
    H = _H()
    from . import holds

    details = {**({"review": context} if context else {}), **({"refusal": refusal} if refusal else {})}
    until = H.shift(H.now(), seconds=H.QUARANTINE_COOLDOWN_S)
    holds.put(conn, holds.QUARANTINE, "bot", slug, actor=TICO_ACTOR, reason=reason, details=details, until_at=until)
    H.event(conn, TICO_ACTOR, "quarantine", bot_actor(slug), {"reason": reason, **details})
    # The status line people read says what the check matched, not the rule's own words.
    focus = (
        f"Paused for review: the safety check stopped a {context['what']} naming {context['found']}"
        if context and context.get("found")
        else reason
    )
    try:
        H.status_set(conn, TICO_ACTOR, slug, state="quarantined", focus=focus, reason=reason)
    except H.Refused:
        pass
    return H.bot(conn, slug)


QUARANTINE_LIFTED = "Do not retry this action; leave a note for a person if you still need it."


def quarantine_lifted_note(conn: Any, slug: Any):
    """When a quarantine lifts (the cooldown, or a person or Agent Ops clearing it), a quiet note for the bot's next
    run: the refusal that stopped it and not to retry it. While quarantined nobody could tell it why, and a bot
    back from a cooldown retried the same refused write. Read before its hold is released."""
    H = _H()
    hold: dict[str, Any] = H.quarantine_hold(conn, slug) or {}
    detail: dict[str, Any] = H._json(hold.get("details"), {}) or {}
    review, refused = (
        cast("dict[str, Any]", H.quarantine_review(conn, slug) or {}),
        cast("dict[str, Any]", detail.get("refusal") or {}),
    )
    if review.get("what"):
        what = f"the safety check stopped a {review['what']}" + (
            f" naming {review['found']}" if review.get("found") else ""
        )
    elif refused.get("detail"):
        what = f"{refused['detail']} ({refused.get('rule')})"
    else:
        what = hold.get("reason") or "a refused write"
    body = f"You were quarantined and are back. The refusal that stopped you: {what}. {H.QUARANTINE_LIFTED}"
    ident = H.new_id()
    conn.execute(
        "INSERT INTO notes(id,from_actor,to_actor,body,created_at) VALUES(?,?,?,?,?)",
        (ident, TICO_ACTOR, bot_actor(slug), body[: H.NOTE_MAX], H.now()),
    )
    H.event(conn, TICO_ACTOR, "note.create", ident, {"to": bot_actor(slug), "quarantine": True})
