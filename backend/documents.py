"""The market notes behind `/api/company-docs`, which the Market page reads (Core docs under `market/`, reached through
backend/modules/market/market.py narrative pages). Company docs are `backend/docs.py`, served from `/api/v2/docs`.
"""

from fastapi import Request

from . import api_routing, area_hooks
from .deps import Injected
from .store import Problem


def document(c, auth, who, doc_id):
    auth.domain(who)
    page = area_hooks.market().note(c, doc_id)
    if not page:
        raise Problem("not_found", "Document not found or unavailable to this account", 404)
    return page


router = api_routing.router()


@router.get("/api/company-docs")
def catalog(request: Request, deps: Injected, collection: str = "market"):
    """The market page's notes. Company docs are `/api/v2/docs`."""
    who = request.state.identity
    deps.auth.domain(who)
    if collection != "market":
        raise Problem("collection", "Company docs moved to /api/v2/docs; this lists the market notes only", 422)
    with deps.store.read() as c:
        pages = area_hooks.market().notes(c)
        return {
            "collection": collection,
            "collection_counts": {"market": len(pages)},
            "documents": [{k: v for k, v in page.items() if k != "content"} for page in pages],
            "proposals": [],
            "errors": [],
            "sync": {"running": False, "state": None, "error": None},
        }


@router.get("/api/company-docs/{doc_id:path}")
def detail(request: Request, doc_id: str, deps: Injected):
    with deps.store.read() as c:
        return document(c, deps.auth, request.state.identity, doc_id)
