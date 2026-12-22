"""Connect cards: a bot's message that shows the person the live Connect button for Google in place (`refs.shows`,
`connect:google`). The web app draws it from the reader's own Google state (web/src/conversation/Message.tsx), so the
card never offers a button that does not work for them.

When the person finishes connecting (their own Google sign-in, or as an admin the Workspace key's first passing check),
the bot that showed them the newest such card in the last hour hears it once, as the person's own next message in that
chat, as a saved key card's bot does (backend/credential_cards.py): it checks the connection and confirms without being
asked again. One wake per card, never one without a card."""

import logging
import sqlite3
from collections.abc import Callable
from typing import Any

from .store import H, Problem

GOOGLE = "connect:google"
# What a client may put in a message's refs.shows. A live browser's (`browser:<tool>/<account>`) is the server's own
# (backend/browser_commands.py), never a client's.
SHOWS = frozenset({GOOGLE})
# A mail setup's Confirm card (`mail_setup:<id>`, backend/modules/channels/mail/mail_setup.py): the reader's own rights
# decide what it offers them, and the server takes it only for a setup its sender may read.
MAIL_SETUP = "mail_setup:"
# An owner's mandate for those setups (`mail_mandate:<id>`, backend/modules/channels/mail/mail_mandate.py). Only Tico posts
# this one: a yes answers it, so no message a client writes may look like it.
MAIL_MANDATE = "mail_mandate:"
WINDOW_MINUTES = 60  # a card older than this is not what the person just finished
DONE = "connect_done"  # the wake's ref: the card it answers, which makes it once per card

log = logging.getLogger("tico.connect_cards")


def check(values: object, may_show_setup: Callable[[str], bool] = lambda _sid: False) -> None:
    """A client's refs.shows: a short list of the cards in SHOWS, or a mail setup's card that `may_show_setup(id)`
    allows. Anything else is refused."""

    def known(value: object) -> bool:
        if not isinstance(value, str):
            return False
        if value.startswith(MAIL_SETUP):
            return bool(value[len(MAIL_SETUP) :]) and may_show_setup(value[len(MAIL_SETUP) :])
        return value in SHOWS

    if not isinstance(values, list) or not values or len(values) > 4 or not all(known(value) for value in values):
        raise Problem("reference", "shows takes " + ", ".join(sorted(SHOWS)) + " or mail_setup:<id>", 422)


def without_posted(refs: dict[str, Any], posted: Callable[[str], bool]) -> dict[str, Any]:
    """A message's refs without the mail setup cards its recipient already has from Tico (`posted(id)`): one card per
    setup, not one more each time a bot shows it."""
    shows = refs.get("shows")
    if not shows:
        return refs
    kept = [v for v in shows if not (v.startswith(MAIL_SETUP) and posted(v[len(MAIL_SETUP) :]))]
    return {**{k: v for k, v in refs.items() if k != "shows"}, **({"shows": kept} if kept else {})}


def connected(c: sqlite3.Connection, person: str, what: str) -> str | None:
    """`person` (human:<id>) just connected `what` (their mailbox, or the Workspace's domain): wake the bot behind the
    newest Connect card shown to them in the last hour, once for that card. Best effort, in the caller's transaction:
    a wake that cannot be written is rolled back alone and never undoes the connection. The wake's id, or None."""
    if not person.startswith("human:"):
        return None
    since = H.shift(H.now(), minutes=-WINDOW_MINUTES)
    card = c.execute(
        "SELECT m.id,m.sender_id,m.conversation_id FROM messages m WHERE m.recipient_id=? AND m.created_at>=? "
        "AND m.sender_id LIKE 'bot:%' AND m.deleted_at IS NULL "
        "AND EXISTS (SELECT 1 FROM json_each(m.refs,'$.shows') WHERE value=?) ORDER BY m.created_at DESC LIMIT 1",
        (person, since, GOOGLE),
    ).fetchone()
    if card is None:
        return None
    bot, card_id = str(card["sender_id"]), str(card["id"])
    told = c.execute(
        "SELECT 1 FROM messages WHERE recipient_id=? AND created_at>=? AND json_extract(refs,'$." + DONE + "')=?",
        (bot, since, card_id),
    ).fetchone()
    room = H.conversation(c, card["conversation_id"])
    if told or not room or not H.bot(c, bot):
        return None
    c.execute("SAVEPOINT connect_card_wake")
    try:
        said = f"Connected Google for {what}. Check it now and confirm."
        # The write a saved key card's wake uses (backend/credential_cards.py).
        sent: Any = H._write_message(c, person, bot, said, room, "say", {DONE: card_id}, None, None)  # pyright: ignore[reportPrivateUsage] - hubdb's message write, as credential_cards calls it
    except Exception:  # the connection stands whatever happens to the wake
        c.execute("ROLLBACK TO connect_card_wake")
        log.exception("connect card wake failed for card %s", card_id)
        return None
    finally:
        c.execute("RELEASE connect_card_wake")
    return str(sent["id"])
