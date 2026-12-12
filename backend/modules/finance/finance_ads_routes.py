"""Finance's ad spend over HTTP (API v2): the Finance card on a Google Ads or Meta Ads tool's page reads and saves the
import (backend/modules/finance/finance/ads.py) and picks the bot each ad account counts for. Finance admins only; everyone else is
refused. A save that switches the import on, or a run asked for, rings the import worker after the commit."""

from fastapi import Path, Query, Request
from pydantic import Field

from ... import api_routing
from ...deps import Injected, of as deps_of
from .finance import ad_import
from .finance import ads as finance_ads
from .finance import actions as finance
from .finance import campaigns as finance_campaigns
from .finance_routes import problem
from ...models import Contract
from ...api_contract import api_v2
from ...api_answers.finance import FinanceAdAccount, FinanceAdAccounts, FinanceCampaigns

DAY = r"^\d{4}-\d{2}-\d{2}$"


class FinanceAdImportRequest(Contract):
    """A tool's ad spend import: on or off, the first day it reads, the books line spend books as, and which stored
    key holds each value the platform needs ({slot: credential id}, null to clear one). Left out: kept as saved."""

    tool_id: str = Field(min_length=1, max_length=120)
    enabled: bool
    history_from: str | None = Field(None, pattern=DAY)
    account_id: str | None = Field(None, max_length=120)
    credentials: dict[str, str | None] | None = None


class FinanceAdRunRequest(Contract):
    """Import a tool's ad spend now instead of at the next 4-hourly run."""

    tool_id: str = Field(min_length=1, max_length=120)


class FinanceAdAccountPatch(Contract):
    """The bot an ad account's spend counts for, by its slug or id (it is kept and answered as the id); null when no
    bot."""

    bot_slug: str | None = Field(..., max_length=120)


router = api_routing.router()


def viewer(request):
    auth = deps_of(request).auth
    who = request.state.identity
    auth.domain(who)
    return who


def guarded(fn):
    try:
        return fn()
    except finance.FinanceError as e:
        raise problem(e) from None


@router.get(
    "/api/v2/finance/ad-accounts",
    **api_v2(
        "Finance",
        "listFinanceAdAccounts",
        "A Google Ads or Meta Ads tool's ad spend (finance admins): whether Finance imports it every 4 hours and from which day, the books line it books as, which stored keys hold each value (names only), the last import's result, and each ad account with the bot it counts for and its spend this month in cents",
        FinanceAdAccounts,
    ),
)
def finance_ad_accounts(request: Request, deps: Injected, tool_id: str = Query(..., min_length=1, max_length=120)):
    """A Google Ads or Meta Ads tool's ad spend: the import's settings and last result, the keys it can use, and
    each ad account with the bot it counts for and its spend this month."""
    store = deps.store
    who = viewer(request)

    def read():
        with store.read() as c:
            return finance_ads.view(c, who.actor, tool_id)

    return guarded(read)


@router.get(
    "/api/v2/finance/campaigns",
    **api_v2(
        "Finance",
        "listFinanceCampaigns",
        "The ad campaigns the caller sees for a month (YYYY-MM): each with its owner (a team or teammate, inherited when it is the account's bot), its spend, clicks, conversions and cost per conversion in cents, by spend, with totals",
        FinanceCampaigns,
    ),
)
def finance_campaigns_month(
    request: Request, deps: Injected, month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
):
    """The ad campaigns the viewer sees for a month (YYYY-MM), each with its owner, its spend, clicks, conversions
    and cost per conversion, by spend; the totals over them. Cut to the viewer like every read."""
    store = deps.store
    who = viewer(request)

    def read():
        with store.read() as c:
            return finance_campaigns.read(c, who.actor, month)

    return guarded(read)


@router.post(
    "/api/v2/finance/ad-imports",
    **api_v2(
        "Finance",
        "saveFinanceAdImport",
        "Save a tool's ad spend import (finance admins): on or off, history_from, the books line and {slot: credential id}. One enabled import per platform (409 otherwise); switching on asks for a run at once",
        FinanceAdAccounts,
    ),
)
def finance_ad_import_save(request: Request, body: FinanceAdImportRequest, deps: Injected):
    """Save a tool's ad spend import. Switching it on asks for a run at once."""
    mutate = deps.mutate
    who = viewer(request)

    def work(c):
        return guarded(
            lambda: finance_ads.configure(
                c,
                who.actor,
                body.tool_id,
                enabled=body.enabled,
                history_from=body.history_from,
                account_id=body.account_id,
                credentials=body.credentials,
            )
        )

    saved = mutate(request, body, work)
    if body.enabled:
        ad_import.ring()
    return saved


@router.post(
    "/api/v2/finance/ad-imports/run",
    **api_v2(
        "Finance",
        "runFinanceAdImport",
        "Import an enabled tool's ad spend now instead of at the next 4-hourly run (finance admins)",
        FinanceAdAccounts,
    ),
)
def finance_ad_import_run(request: Request, body: FinanceAdRunRequest, deps: Injected):
    """Import a tool's ad spend now."""
    mutate = deps.mutate
    who = viewer(request)
    saved = mutate(request, body, lambda c: guarded(lambda: finance_ads.run_now(c, who.actor, body.tool_id)))
    ad_import.ring()
    return saved


@router.patch(
    "/api/v2/finance/ad-accounts/{ad_account_id}",
    **api_v2(
        "Finance",
        "updateFinanceAdAccount",
        "Pick the bot an ad account's spend counts for, or null for none (finance admins)",
        FinanceAdAccount,
    ),
)
def finance_ad_account_patch(
    request: Request,
    body: FinanceAdAccountPatch,
    deps: Injected,
    ad_account_id: str = Path(..., min_length=1, max_length=120),
):
    """Pick the bot an ad account's spend counts for (null: none)."""
    mutate = deps.mutate
    who = viewer(request)
    return mutate(
        request, body, lambda c: guarded(lambda: finance_ads.assign(c, who.actor, ad_account_id, body.bot_slug))
    )
