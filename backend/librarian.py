"""The Librarian: the built-in bot that answers questions from the team's docs (docs/librarian.md).

A person's question (`POST /api/v2/docs/ask`) goes to one private docs room per person
(`rooms.DOCS_ROOM`, scope personal, owner_actor the person), the same machinery as the Assistant's
room: only they read it, the owner and administrators included (`Auth.conversation`). The response
carries the instant search results, so the page shows matches at once, and the room id, so it can
follow the Librarian's answer on `/api/v2/events` (backend/events.py).

The Librarian acts as itself, never as the person. It only reads docs (`tico doc ...`) and fetches
public links on its own computer (`tico doc fetch`), so nothing it does needs a person's identity and
none is mapped to it. A bot that wants an answer sends the Librarian a DM flagged needs-action (`tico doc ask`),
the ordinary message path, which needs nothing here.
"""

import asyncio
from typing import TYPE_CHECKING

from fastapi import Request

from . import api_routing
from . import area_hooks
from . import models as M
from . import rooms
from .assistant import Internal
from .docs import SEARCH_QUERY_MAX_LENGTH
from .store import H, Problem
from .api_contract import api_v2
from .deps import Injected

if TYPE_CHECKING:
    from .onboarding import Onboarding

LIBRARIAN = "librarian"
NAME = "Librarian"
RESULT_LIMIT = 8


def availability(c, who):
    bot = H.bot(c, LIBRARIAN)
    state = bot["state"] if bot else "missing"
    return {
        "available": state == "active",
        "state": state,
        "bot": LIBRARIAN,
        "name": NAME,
        "can_turn_on": who.role == "owner" and state != "active" and state != "quarantined",
    }


def find_room(c, actor):
    row = c.execute(
        "SELECT id FROM conversations WHERE scope='personal' AND owner_id=? AND room_key=? "
        "AND closed_at IS NULL ORDER BY created_at LIMIT 1",
        (actor, rooms.DOCS_ROOM),
    ).fetchone()
    return H.conversation(c, row["id"]) if row else None


def ensure_room(c, actor):
    return find_room(c, actor) or H.open_conversation(
        c,
        actor,
        [actor, "bot:" + LIBRARIAN],
        kind="chat",
        subject="Docs",
        scope=rooms.PERSONAL,
        owner_actor=actor,
        room_key=rooms.DOCS_ROOM,
    )


async def _search(request, question):
    """The instant results: stream A's `GET /api/v2/docs/search` (internal, indexed external and linked docs), read as the
    person with the credential they came in with, so it shows exactly what the Docs page would."""
    data = await Internal(request).get("docs/search", q=question, collection="all", limit=RESULT_LIMIT)
    return list((data or {}).get("results") or [])[:RESULT_LIMIT]


RESEARCH_PLAYBOOK = "playbooks/research-a-section.md"


def research_target(c, target):
    """What a research request adds to: an internal doc, a market page or a market entity, as
    (kind, id, title). Locked docs are refused here: the Librarian could not save its edit."""
    doc = c.execute(
        "SELECT id,title,path,locked FROM docs WHERE (id=? OR path=?) AND archived=0", (target, target)
    ).fetchone()
    if doc:
        if doc["locked"]:
            raise Problem("locked", "This doc is locked: unlock it first so the " + NAME + " can add to it", 409)
        return "doc", doc["id"], doc["title"] or doc["path"]
    page = next((p for p in area_hooks.market().pages() if p[0] == target and p[0] != "market/weekly-delta"), None)
    if page:
        return "market page", page[0], page[1]
    row = c.execute(
        "SELECT id,name FROM entities WHERE id=? AND status NOT IN ('retired','merged')", (target,)
    ).fetchone()
    if row:
        return "market entity", row["id"], row["name"] or row["id"]
    raise Problem("not_found", "That is not a doc, a market page or a market entry the " + NAME + " can add to", 404)


def free_title(c, actor, want):
    """A title this request can still open: Tico refuses a second open task with the same one."""
    marks = ",".join("?" * len(H.ACTIVE_STATUSES))
    for n in range(1, 20):
        title = want if n == 1 else f"{want} ({n})"
        if not c.execute(
            f"SELECT 1 FROM tasks WHERE requester_id=? AND owner_id=? AND title=? AND status IN ({marks})",
            (actor, "bot:" + LIBRARIAN, title, *H.ACTIVE_STATUSES),
        ).fetchone():
            return title
    raise Problem("busy", "The " + NAME + " already has many research requests from you for this page", 409)


def research(c, auth, who, body):
    """A person's research request is one task to the Librarian, as the market setup is
    (backend/getting_started.py): it searches the web, then writes what it found, cited, into
    that page. The task is where its note and the changed version land."""
    from . import rooms

    if not availability(c, who)["available"]:
        raise Problem("librarian_off", "The " + NAME + " is off", 409)
    kind, target, title = research_target(c, body.target.strip())
    if kind != "doc":
        area_hooks.market().require_writer(who)  # the market is the owner's and the Librarian's to change
    section = body.section.strip()
    where = f'the section "{section}" of the {kind} "{title}"' if section else f'the {kind} "{title}"'
    text = "\n".join(
        [
            f"Research this and add what you find to {where}. Follow {RESEARCH_PLAYBOOK}.",
            "",
            f"Kind: {kind}",
            f"Target: {target}",
            f"Section: {section or 'the whole page'}",
            "",
            "Their instructions:",
            "",
            body.instructions.strip(),
        ]
    )
    name = f"Research: {title}" + (f" · {section}" if section else "")
    task = H.task_create(
        c,
        who.actor,
        free_title(c, who.actor, name[:180]),
        text,
        "bot:" + LIBRARIAN,
        allow_planned=True,
        labels=["research"],
        conversation_id=rooms.task_conversation_id(c, auth, "bot:" + LIBRARIAN, who.actor),
    )
    H.event(c, who.actor, "librarian.research_requested", task["id"], {"target": target, "kind": kind})
    return {"task_id": task["id"], "bot": LIBRARIAN, "kind": kind, "target": target}


def person(request):
    """A person, or Agent Ops acting with one's delegated rights (it then has their role)."""
    who = request.state.identity
    if who.actor == "bot:botops":
        raise Problem(
            "forbidden",
            "Agent Ops does this only for the person who asked it to; the " + NAME + " turns on for the owner",
            403,
        )
    if who.role not in ("owner", "human"):
        raise Problem(
            "identity",
            "Bots ask the " + NAME + " with `tico doc ask` (a DM flagged needs-action); this route is for people",
            403,
        )
    return who


router = api_routing.router()


@router.get(
    "/api/v2/librarian",
    **api_v2("Docs", "getLibrarian", "Whether the Librarian is on, and whether the caller can turn it on", "Librarian"),
)
def librarian(request: Request, deps: Injected):
    store = deps.store
    who = person(request)
    with store.read() as c:
        return availability(c, who)


@router.post(
    "/api/v2/librarian/turn-on",
    **api_v2(
        "Docs",
        "turnOnLibrarian",
        "Owner only: add the Librarian from the catalog (or wake a planned one) and activate it",
    ),
)
def turn_on(request: Request, body: M.Empty, deps: Injected):
    mutate = deps.mutate
    onboarding: Onboarding = request.app.state.onboarding
    who = person(request)
    if who.role != "owner":
        raise Problem("forbidden", "Only the owner turns the " + NAME + " on", 403)
    return mutate(request, body, lambda c: onboarding.turn_on_librarian(c, who))


@router.post(
    "/api/v2/librarian/research",
    **api_v2(
        "Docs",
        "requestLibrarianResearch",
        "Ask the Librarian to research the web and add what it finds, cited, to one doc, market page or market entity (`target`), optionally one `section` of it; it files one task to the Librarian",
        "LibrarianResearchFiled",
    ),
)
def research_request(request: Request, body: M.LibrarianResearch, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    who = person(request)
    auth.domain(who)
    return mutate(request, body, lambda c: research(c, auth, who, body))


@router.get(
    "/api/v2/librarian/conversations",
    **api_v2(
        "Docs",
        "listDocsConversations",
        "The caller's private Docs conversations, including archived ones; limit and offset page back",
        "DocsConversations",
    ),
)
def conversations(request: Request, deps: Injected, limit: int = 20, offset: int = 0):
    store = deps.store
    auth = deps.auth
    who = person(request)
    auth.domain(who)
    limit, offset = max(1, min(limit, 100)), max(0, offset)
    with store.read() as c:
        rows = c.execute(
            "SELECT v.id,v.created_at,v.last_message_at,v.closed_at,"
            "COALESCE((SELECT substr(m.body,1,160) FROM messages m WHERE m.conversation_id=v.id "
            "AND m.sender_id=v.owner_id ORDER BY m.rowid LIMIT 1),v.subject,'Docs') AS title "
            "FROM conversations v WHERE v.scope='personal' AND v.owner_id=? AND v.room_key=? "
            "ORDER BY COALESCE(v.last_message_at,v.created_at) DESC,v.id DESC LIMIT ? OFFSET ?",
            (who.actor, rooms.DOCS_ROOM, limit + 1, offset),
        ).fetchall()
        return {
            "conversations": [dict(row) for row in rows[:limit]],
            "next_offset": offset + limit if len(rows) > limit else None,
        }


@router.post(
    "/api/v2/librarian/conversations/{cid}/reopen",
    **api_v2(
        "Docs",
        "reopenDocsConversation",
        "Make the caller's own Docs conversation current, archiving their current one; 409 busy while it is answering",
        "DocsReopened",
    ),
)
def reopen(request: Request, cid: str, body: M.Empty, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    who = person(request)

    def work(c):
        room = auth.conversation(c, who, cid)
        if (
            room.get("scope") != rooms.PERSONAL
            or room.get("room_key") != rooms.DOCS_ROOM
            or room.get("owner_id") != who.actor
        ):
            raise Problem("conversation", "That is not your docs conversation", 422)
        if room.get("closed_at"):
            # Keep one current Docs room and the same busy guard as New chat.
            rooms.archive_personal_room(c, who.actor, rooms.DOCS_ROOM)
            c.execute("UPDATE conversations SET closed_at=NULL WHERE id=?", (cid,))
            H.event(c, who.actor, "conversation.reopen", cid, {"scope": rooms.PERSONAL})
        return {"conversation_id": cid}

    return mutate(request, body, work)


def _send(auth, mutate, request, body, who, results):
    def work(c):
        if not availability(c, who)["available"]:
            raise Problem("librarian_off", "The " + NAME + " is off", 409)
        if body.new_conversation and body.conversation_id:
            raise Problem("conversation", "Ask in a conversation or start a new one, not both", 422)
        if body.new_conversation:
            rooms.archive_personal_room(c, who.actor, rooms.DOCS_ROOM)  # 409 busy while it is answering
            room = ensure_room(c, who.actor)
        elif body.conversation_id:
            room = auth.conversation(c, who, body.conversation_id)  # someone else's room is a 403
            if room.get("room_key") != rooms.DOCS_ROOM or room.get("owner_id") != who.actor or room.get("closed_at"):
                raise Problem("conversation", "That is not your docs conversation", 422)
        else:
            room = ensure_room(c, who.actor)
        message = H.say(
            c,
            who.actor,
            "bot:" + LIBRARIAN,
            body.question,
            conversation_id=room["id"],
            kind="say",
            refs={"docs_ask": True},
        )
        H.event(c, who.actor, "docs.ask", message["id"], {"conversation": room["id"]})
        return {"conversation_id": room["id"], "message_id": message["id"], "results": results}

    return mutate(request, body, work)


@router.post(
    "/api/v2/docs/ask",
    **api_v2(
        "Docs",
        "askDocs",
        "Ask the Librarian a question about the team's docs. It goes to the caller's own private docs conversation; `results` is the instant search (same shape as docs/search) and the answer streams on GET /api/v2/events?topics=messages,runs&conversation={cid}",
        "DocsAsked",
    ),
)
async def ask(request: Request, body: M.DocsAsk, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    who = person(request)
    # Instant search uses the search route's bounded query. The Librarian gets the whole question.
    results = await _search(request, body.question[:SEARCH_QUERY_MAX_LENGTH])
    return await asyncio.to_thread(_send, auth, mutate, request, body, who, results)
