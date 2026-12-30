# pyright: strict
"""Turning Finance off, over HTTP (A-6): the turn-off sheet's inline resolve actions in Settings > Modules. Owners and
admins only, as for the module's state (backend/module_state.py), and only while Finance runs: a company that runs it
off has none of these routes.

- POST /api/v2/finance/turn-off/freeze-cards freezes every active card no owner kept active, one card_freeze action
  each as the caller (finance/turn_off.py `freeze_cards`), so each freeze is gated, logged and sent to the bank as any is.
- POST /api/v2/finance/turn-off/acknowledge keeps one card active ("Keep active, managed in the bank": no Tico limits
  apply once Finance is off) or keeps the current Agent Tools key stopped ("Keep the key stopped"), for this turn-off.

The blockers themselves are read with the module: GET /api/v2/modules and GET /api/v2/modules/finance/preflight."""

import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any, Literal, cast

from fastapi import Request
from pydantic import Field

from ... import api_routing, module_state
from ...api_contract import api_v2, error
from ...deps import Injected
from ...models import Contract
from .finance import turn_off
from .finance.core.errors import FinanceError

router = api_routing.router()

STATUS = {"not_found": 404, "invalid": 422, "not_available": 409}


class FreezeCards(Contract):
    """Freeze every active card an owner did not keep active."""


class Acknowledge(Contract):
    """Keep one card active (`card`, with its id) or the current Agent Tools key stopped (`gateway_key`) for this
    turn-off; `keep: false` takes it back."""

    what: Literal["card", "gateway_key"]
    card_id: str = Field("", max_length=80)
    keep: bool = True


def _store() -> Any:
    from ... import store

    return store


def _admin(deps: Any, request: Request) -> Callable[[Any], None]:
    auth: Any = deps.auth
    who = request.state.identity

    def admin(identity: Any) -> None:
        auth.domain(identity)
        if not auth.bot_admin(identity):
            raise _store().Problem("forbidden", "Only an owner or an admin turns Finance off", 403)

    admin(who)
    return lambda c: admin(auth.fresh_identity(c, who))


def _problem(e: FinanceError) -> Exception:
    return cast(Exception, _store().Problem(e.code, e.message, STATUS.get(e.code, 409)))


@router.post(
    "/api/v2/finance/turn-off/freeze-cards",
    **api_v2(
        "Finance",
        "freezeCardsForTurnOff",
        "While Finance turns off: freeze every active card no owner kept active, one card_freeze action each as the "
        "caller. What each card came to. Owners and admins.",
        dict[str, Any],
        responses={
            "403": error("forbidden: only an owner or an admin turns Finance off."),
            "409": error("not_available: Finance is not turning off."),
        },
    ),
)
def freeze_cards(request: Request, body: FreezeCards, deps: Injected) -> dict[str, Any]:
    again = _admin(deps, request)
    actor = str(request.state.identity.actor)
    key = (request.headers.get("idempotency-key") or "").strip() or "turn-off-freeze"

    def work(c: sqlite3.Connection) -> dict[str, Any]:
        if not turn_off.turning_off(c):
            raise _problem(FinanceError("not_available", "Finance is not turning off"))
        return {"cards": turn_off.freeze_cards(c, actor, key)}

    return cast(dict[str, Any], deps.mutate(request, body, work, check=again, durable=True))


@router.post(
    "/api/v2/finance/turn-off/acknowledge",
    **api_v2(
        "Finance",
        "acknowledgeForTurnOff",
        "While Finance turns off: keep one card active (managed in the bank, no Tico limits apply) or keep the current "
        "Agent Tools key stopped, for this turn-off; keep false takes it back. Owners and admins.",
        module_state.Readiness,
        responses={
            "403": error("forbidden: only an owner or an admin turns Finance off."),
            "404": error("not_found: no card has this id."),
            "409": error("not_available: Finance is not turning off."),
        },
    ),
)
def acknowledge(request: Request, body: Acknowledge, deps: Injected) -> module_state.Readiness:
    again = _admin(deps, request)
    actor = str(request.state.identity.actor)
    settings: object = deps.store.settings
    if body.what == "card" and not body.card_id:
        raise _store().Problem("invalid", "Name the card to keep active", 422)

    def work(c: sqlite3.Connection) -> dict[str, Any]:
        fingerprint = turn_off.current_key(c, settings) if body.what == "gateway_key" else ""
        try:
            turn_off.acknowledge(
                c, body.what, actor, _store().H.now(), card_id=body.card_id, fingerprint=fingerprint, keep=body.keep
            )
        except FinanceError as e:
            raise _problem(e) from None
        return {"ok": True}

    deps.mutate(request, body, work, check=again)
    with cast("AbstractContextManager[sqlite3.Connection]", deps.store.read()) as c:
        return module_state.readiness(c, "finance", settings)
