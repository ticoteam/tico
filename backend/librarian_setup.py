"""The Librarian's first-run setup of Docs (docs/librarian.md#first-run-setup).

The Librarian is built in and active on day one, and still has a guided first run: on a first Docs visit, while Docs holds nothing a person wrote or linked, it asks where the team's docs
  are. The addresses become linked sources at once (a public GitHub repository is indexed, as with Add source), and
  one task, "Set up Docs", has the Librarian read them and build the map of the docs (`playbooks/docs-setup.md`).
  "Skip for now" is each person's own choice; Set up with the Librarian in the Docs menu brings it back.
What a person chose is a row in `preferences`, theirs alone (the same store as `/api/v2/preferences/{key}`).
"""

import json
from typing import Annotated

from fastapi import Request
from pydantic import Field

from . import api_routing
from . import librarian as L
from . import models as M
from .store import H, Problem, encode
from .api_contract import api_v2
from .api_answers.docs import LibrarianSetup
from .deps import Injected

DOCS_KEY = "librarian.docs_setup"
DOCS_TASK = "Set up Docs"
DOCS_PLAYBOOK = "playbooks/docs-setup.md"
MAX_SOURCES = 20
# The Librarian's own map and FAQ, and the built-in constitution (docs.CONSTITUTION_PATH), are not a person's docs:
# Docs is still empty with only those.
OWN_DOCS = "path NOT LIKE '\\_librarian/%' ESCAPE '\\' AND path != 'FAQ.md' AND path != 'rules/constitution.md'"


class DocsSetup(M.Contract):
    sources: list[Annotated[str, Field(max_length=2000)]] = Field(default_factory=list, max_length=MAX_SOURCES)
    note: str = Field(default="", max_length=4000)
    skip: bool = False


def _load(c, actor, key):
    row = c.execute("SELECT value FROM preferences WHERE actor=? AND key=?", (actor, key)).fetchone()
    try:
        value = json.loads(row[0]) if row else {}
    except ValueError:
        value = {}
    return value if isinstance(value, dict) else {}


def _save(c, actor, key, value):
    c.execute(
        "INSERT INTO preferences(actor,key,value,updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(actor,key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (actor, key, encode(value), H.now()),
    )


def _task(c, task_id, requester=None):
    """A setup task's id and status: only ever a task to the Librarian, and the person's own when one is named."""
    if not isinstance(task_id, str) or not task_id:
        return None
    row = c.execute(
        "SELECT id,status,requester_id,created_at FROM tasks WHERE id=? AND owner_id=?", (task_id, "bot:" + L.LIBRARIAN)
    ).fetchone()
    if not row or requester and row["requester_id"] != requester:
        return None
    return {"id": row["id"], "status": row["status"], "created_at": row["created_at"]}


def _docs_task(c):
    """The newest "Set up Docs" task anyone filed: once there is one, Docs is past its first visit."""
    row = c.execute(
        "SELECT id FROM tasks WHERE owner_id=? AND (title=? OR title LIKE ?) ORDER BY created_at DESC LIMIT 1",
        ("bot:" + L.LIBRARIAN, DOCS_TASK, DOCS_TASK + " (%)"),
    ).fetchone()
    return _task(c, row["id"]) if row else None


def docs_empty(c):
    """Nothing a person wrote or linked: no live source and no internal doc besides the Librarian's own."""
    if c.execute("SELECT 1 FROM linked_docs WHERE archived=0 LIMIT 1").fetchone():
        return False
    return not c.execute(f"SELECT 1 FROM docs WHERE archived=0 AND {OWN_DOCS} LIMIT 1").fetchone()


def view(c, who):
    available = L.availability(c, who)["available"]
    docs = _load(c, who.actor, DOCS_KEY)
    task = _docs_task(c)
    empty = docs_empty(c)
    return {
        "available": available,
        "docs": {
            "show": available and empty and not task and not docs.get("skipped"),
            "empty": empty,
            "skipped": bool(docs.get("skipped")),
            "task": task,
        },
    }


def docs_text(sources, note):
    lines = [f"Set up our Docs from the places a person said our docs are. Follow {DOCS_PLAYBOOK}.", ""]
    if sources:
        lines += ["They are linked sources in Docs now; a public GitHub repository is being indexed:", ""]
        lines += [f"- {row['title']}: {row['url']} (source {row['id']})" for row in sources]
        lines.append("")
    if note:
        lines += ["What they said about where the docs are:", "", note, ""]
    lines += [
        "Read each source the way `playbooks/refresh-the-map.md` walks a linked doc, then build the map "
        "of the docs (`_librarian/index.md`, `_librarian/where-things-live.md`, `_librarian/glossary.md`). "
        "A place you cannot read (a login, a private drive) goes in `_librarian/missing.md` with what a person "
        "can do: import the files, or share a public link. Finish with a note that says what you read and "
        "what you could not."
    ]
    return "\n".join(lines)


def setup_docs(c, auth, who, body):
    state = _load(c, who.actor, DOCS_KEY)
    if body.skip:
        state["skipped"] = True
        _save(c, who.actor, DOCS_KEY, state)
        return view(c, who)
    if not L.availability(c, who)["available"]:
        raise Problem("librarian_off", "The " + L.NAME + " is off", 409)
    note = body.note.strip()
    urls = list(dict.fromkeys(url.strip() for url in body.sources if url.strip()))
    if not urls and not note:
        raise Problem("validation", "Add a link to your docs, or say where they are", 422)
    from .docs import LinkCreate, add_link

    sources = []
    for url in urls:
        try:
            linked = add_link(c, who.actor, LinkCreate(url=url))
        except Problem as exc:
            if exc.code == "validation":
                raise Problem(
                    "validation", f"{url} is not a web address: use one that starts with https://", 422
                ) from exc
            if exc.code != "already_linked":
                raise
            linked = exc.extra["linked"]
        sources.append({"id": linked["id"], "url": linked["url"], "title": linked["title"], "kind": linked["kind"]})
    title = L.free_title(c, who.actor, DOCS_TASK)
    from . import rooms

    task = H.task_create(
        c,
        who.actor,
        title,
        note,  # the person's own words are the request; the steps are the Librarian's instructions, in its run
        "bot:" + L.LIBRARIAN,
        instructions=docs_text(sources, note),
        allow_planned=True,
        labels=["docs-setup"],
        conversation_id=rooms.task_conversation_id(c, auth, "bot:" + L.LIBRARIAN, who.actor),
    )
    _save(c, who.actor, DOCS_KEY, {"skipped": False, "task_id": task["id"]})
    H.event(c, who.actor, "librarian.docs_setup_requested", task["id"], {"sources": len(sources)})
    return {"task_id": task["id"], "bot": L.LIBRARIAN, "sources": sources}


router = api_routing.router()


@router.get(
    "/api/v2/librarian/setup",
    **api_v2(
        "Docs",
        "getLibrarianSetup",
        "The Librarian's first-run setup for the caller: whether Docs asks where the docs are",
        LibrarianSetup,
    ),
)
def read(request: Request, deps: Injected):
    store = deps.store
    auth = deps.auth
    who = L.person(request)
    auth.domain(who)
    with store.read() as c:
        return view(c, who)


@router.post(
    "/api/v2/librarian/setup/docs",
    **api_v2(
        "Docs",
        "setUpDocs",
        "Add the places the caller's docs are as sources and file one \"Set up Docs\" task to the Librarian; `skip` hides the first-visit question for the caller only",
    ),
)
def docs(request: Request, body: DocsSetup, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    who = L.person(request)
    auth.domain(who)
    return mutate(request, body, lambda c: setup_docs(c, auth, who, body))
