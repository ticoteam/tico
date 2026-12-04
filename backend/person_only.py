"""What stays a person's, whoever asks the Strategy Owner to do it (docs/strategy-bot.md, "What stays yours").

"Always the person's" (`PERSON_ONLY`) is checked on the server (`gate`): anything that raises cost (wake schedules,
routines, models), publishing, sending outside the company, adding or removing bots, changing a goal or KPI target,
changing the vision, changing a bot's instructions, and any task for a person. The Strategy Owner never does these,
itself or acting for someone: each try is refused like any other write (`Proposed`), and once it is rolled back
(backend/store.py `refused`) `settle` files it in the owner's Needs you, saying what it wanted and why it can't do it
itself. Anyone else passes: their own rights are checked by the route."""

from . import person_asks
from . import hubdb as H
from . import task_trigger_rules as triggers

STRATEGY_BOT = "bot:strategy-owner"

# What stays the person's: the kind, and the words the owner reads in Needs you.
PERSON_ONLY = {
    "cost": "anything that raises cost (wake schedules, routines, models)",
    "publish": "publishing",
    "send": "sending anything outside the company",
    "bots": "adding or removing bots",
    "target": "changing a goal or KPI target",
    "vision": "changing the company's vision or description",
    "instructions": "changing a bot's instructions",
    "person_task": "a task for a person",
}

# A line is kept with TASK where a task's title goes, and named when it is said (`_say`): a company task by its title
# as it is now, a private one by no title.
TASK = "{task}"
PRIVATE = "a private task"


class Proposed(H.Refused):
    """The Strategy Owner tried something that stays the person's. The write is undone like any refusal, but it is not
    one of the bot's mistakes (it does not count toward quarantine): `settle` files the proposal after the rollback."""

    def __init__(self, kind, what, why="", said=None):
        self.kind, self.what, self.why = kind, what, why
        super().__init__(
            "proposed",
            f"{PERSON_ONLY[kind][0].upper()}{PERSON_ONLY[kind][1:]} stays the owner's: the Strategy Owner does not "
            f"do it. It is now a proposal in the owner's Needs you: {said or what}",
        )


def is_strategy_bot(actor):
    """Whether this write is the Strategy Owner's, itself or acting for the owner."""
    return actor == STRATEGY_BOT or H.VIA.get() == STRATEGY_BOT


def _say(c, line, task_id):
    """`line` with TASK named: a company task by its title, a private one by no title."""
    line = str(line or "")
    if TASK not in line:
        return line
    row = H.task(c, str(task_id)) if task_id else None
    named = "a task" if not row else PRIVATE if H.task_private(c, row) else f'"{row["title"]}"'
    return line.replace(TASK, named)


def gate(c, actor, kind, what, why="", task_id=None):
    """Refuse the Strategy Owner something on the "always the person's" list (`PERSON_ONLY`). Anyone else passes. The
    caller says what was tried, in plain words (`what`, with TASK for the task named by `task_id`); `settle` makes it a
    proposal."""
    if kind not in PERSON_ONLY:
        raise ValueError(kind)
    if is_strategy_bot(actor):
        said = _say(c, " ".join(str(what or "").split())[:500], task_id)
        raise Proposed(kind, said, " ".join(str(why or "").split())[:1000], said)


def _owner(c):
    from . import people as P, views

    roster = views.roster(c) or {}
    person = P.person(roster.get("default_user"), roster) or {}
    return H.human_actor(person["id"]) if person.get("id") else None


def settle(c, exc):
    """After a `Proposed` write is rolled back: one item in the owner's Needs you for what the Strategy Owner tried.
    Returns its task id, or None when there is no owner yet or Tico refused it (the event says why)."""
    from . import strategy_bot

    owner = _owner(c)
    name = strategy_bot.name(c)
    why = PERSON_ONLY[exc.kind] + " stays the owner's"
    title = f"Decide on the {name}'s proposal: {exc.what}"[:200]
    body = (
        f"Please decide whether to make this change yourself; the {name} may not make it.\n"
        + (f"Why it wanted it: {exc.why}\n" if exc.why else "")
        + f"- {exc.what}: {why}\nNothing changed. Make the change yourself if you agree, or close this to leave it."
    )
    made, note = None, "" if owner else "No owner to propose it to yet"
    if owner:
        try:
            # Private, between the owner and the Strategy Owner that asks: it may name a company task by its title,
            # which a person who reads the owner's work may not be allowed to open. The same thing tried again finds
            # the item already waiting (a duplicate), so it is filed once.
            with triggers.savepoint(c):
                ask = f"Decide on my proposal: {exc.what}"
                said = f"I can't make it on my own: {exc.why}" if exc.why else "I can't make it on my own."
                made = person_asks.ask(
                    c, STRATEGY_BOT, owner, title, body, ask, said, bot=STRATEGY_BOT, asker=STRATEGY_BOT, private=True
                )
        except H.Refused as refused:
            note = f"Not in Needs you: {refused.detail or refused.rule}"
    H.event(
        c,
        STRATEGY_BOT,
        "strategy_bot.proposed",
        (made or {}).get("id") or STRATEGY_BOT,
        {"kind": exc.kind, **({"note": note} if note else {})},
    )
    return (made or {}).get("id")
