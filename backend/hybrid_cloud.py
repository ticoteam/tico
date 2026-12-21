"""A self-hosted server linked to its Tico company (backend/company_server.py) can borrow Tico Cloud machines.

It is never a Tico Cloud company: `cloud_access` stays silent about it, so nothing here locks or freezes the server, and
its own computers keep every bot. HQ's word is about the machines alone. A refusal is kept here as a `reason` that
Settings shows and that holds back new machines only:

    needs_public_url          no https address HQ has proved: a cloud machine could not reach this server
    payment_method_required   the company has no card on file (`billing_url` is where to add one)
    frozen                    the company's credit is at or below $0 (`billing_url` is where to top up)
    hub_url_mismatch          HQ proved another address than this server's: Settings > General links it again
    not_configured, not_cloud Tico Cloud is off for this company

The first two and the last mean HQ offers no sizes, so nothing about cloud machines shows. Cloud machines are opt-in: the
first offer of each link leaves every Pool's Tico machines and Burst overflow off (`seed`), and the end of a link turns
them off again (`ended`)."""

from typing import Any
from urllib.parse import urlparse

from . import cloud_access

KEY = "hybrid-cloud"  # {reason, billing_url, at (epoch seconds), link (the connected_at of the link `seed` ran for)}
OFF = ("not_configured", "not_cloud")
UNOFFERED = ("needs_public_url", "payment_method_required", *OFF)
# A readable list says nothing of these: HQ still lists for a company out of credit, and only a create or a start sends
# this server's address. They go with a machine HQ makes or starts.
OUTLAST_LIST = ("frozen", "hub_url_mismatch")
# What HQ's page about the company ends by saying it may burst: it has a card, credit and a proved address, though that
# address need not be the one this server sends, so a mismatch stands.
ELIGIBLE_ENDS = (*UNOFFERED, "frozen")
REASONS = (*UNOFFERED, *OUTLAST_LIST)


def _CM() -> Any:
    from . import cloud_machines

    return cloud_machines


def linked(c: Any, settings: Any = None) -> bool:
    """Whether this is a self-hosted server linked to its company: not a cell, not hosted, no company access word."""
    from . import company_server

    if cloud_access.strict_cell() or getattr(settings, "hosted", ""):
        return False
    return cloud_access.state(c) is None and company_server.linked(c, settings)


def address(settings: Any) -> str | None:
    """The https address HQ checks and a cloud machine calls, or None."""
    from . import company_server

    return company_server.public_url(settings)


def enabled(c: Any, settings: Any = None) -> bool:
    """Whether the manager asks HQ about machines for this server. A caller with no settings goes by the listed sizes,
    which are dropped as soon as the address or the key is gone."""
    if not linked(c, settings):
        return False
    return bool(address(settings)) if settings is not None else bool(_CM().sizes(c))


def _record(c: Any) -> dict[str, Any]:
    found = _CM()._stored_json(c, KEY)
    return found if isinstance(found, dict) else {}


def _link(c: Any) -> str:
    from . import company_server

    return str(company_server.view(c).get("connected_at") or "")


def reason(c: Any) -> str:
    """HQ's last refusal, or ''. One only a new machine can disprove lapses with the credit marks (CREDIT_FRESH): with
    nothing asking for a machine, nothing would ever take it back."""
    CM = _CM()
    found = _record(c)
    code = found.get("reason")
    if code not in REASONS:
        return ""
    if code in OUTLAST_LIST and CM.now() - (found.get("at") or 0) >= CM.CREDIT_FRESH:
        return ""
    return code


def paused(c: Any) -> bool:
    """Whether new cloud machines wait. HQ is asked again FROZEN_RETRY after it refused."""
    CM = _CM()
    return bool(reason(c)) and CM.now() - (_record(c).get("at") or 0) < CM.FROZEN_RETRY


def stranded(c: Any) -> bool:
    """Whether a self-hosted server's cloud machine that is offline is not coming back by itself: the link ended, or
    HQ starts nothing for now. Its bots then belong on the Pool's own computers."""
    if cloud_access.strict_cell() or cloud_access.state(c) is not None:
        return False
    return not enabled(c) or paused(c)


def refused(c: Any, code: str, status: int, billing_url: str | None, at: float) -> bool:
    """Keep a refusal HQ gave about this server's machines. Whether `code` is one of the reasons."""
    code = "frozen" if status == 402 and code not in REASONS else code
    if code not in REASONS:
        return False
    CM = _CM()
    found = _record(c)
    CM._put(c, KEY, {**found, "reason": code, "billing_url": billing_url or found.get("billing_url"), "at": at})
    if code in UNOFFERED:
        unoffer(c)
    return True


def unoffer(c: Any) -> None:
    c.execute("DELETE FROM registry_metadata WHERE key=?", (_CM().SIZES_KEY,))


def clear(c: Any, *codes: str) -> None:
    """Forget the refusal, when it is one of `codes`."""
    found = _record(c)
    if found.get("reason") in codes:
        _CM()._put(c, KEY, {**found, "reason": "", "billing_url": None, "at": 0})


def seeded(c: Any) -> bool:
    return _record(c).get("link") == _link(c)


def seed(c: Any) -> None:
    """HQ has listed sizes. The first time for each link, every Pool starts with Tico machines and Burst overflow off and
    no shared Base is counted: a company's own defaults (one Base, bursting on) would spend credit nobody chose to."""
    if not seeded(c):
        opt_out(c)
        _CM()._put(c, KEY, {**_record(c), "link": _link(c)})


def opt_out(c: Any) -> None:
    CM = _CM()
    CM._put(c, CM.BASES_KEY, 0)
    CM.set_bases_policy(c, "fixed", 0)
    c.execute(
        "UPDATE compute_pools SET tico_machines_mode='off',tico_machines_count=0,tico_machines_min=0,burst_enabled=0"
    )


def ended(c: Any) -> None:
    """The link ended (backend/company_server.py `_forget`): nothing more is made or started, bots out on an overflow
    computer are called home, and the next link asks for its own opt-in. Rows of machines HQ made stay until HQ says."""
    CM = _CM()
    if cloud_access.state(c) is not None or not (_record(c) or CM.sizes(c)):
        return
    c.execute("DELETE FROM registry_metadata WHERE key=?", (KEY,))
    unoffer(c)
    opt_out(c)
    CM.drain_managed_burst(c)


def status(c: Any, settings: Any) -> dict[str, Any]:
    """What Settings > Computers shows: `mode` is hosted (Tico Cloud, or a server Tico runs), hybrid (self-hosted and
    linked) or standalone; `reason` says why cloud machines wait ('' when nothing does)."""
    from . import company_server

    if cloud_access.state(c) is not None or cloud_access.strict_cell() or getattr(settings, "hosted", ""):
        return {"mode": "hosted", "reason": "", "billing_url": None, "linked": company_server.linked(c, settings)}
    if not linked(c, settings):
        return {"mode": "standalone", "reason": "", "billing_url": None, "linked": False}
    company = company_server.hybrid_burst_status(c, settings)
    why = reason(c)
    if not company["public_url"]:
        why = "needs_public_url"
    elif not why and not _CM().sizes(c) and company["has_payment_method"] is False:
        why = "payment_method_required"
    url = (_record(c).get("billing_url") or company["billing_url"]) if why else None
    safe = isinstance(url, str) and urlparse(url).scheme == "https"
    return {"mode": "hybrid", "reason": why, "billing_url": url if safe else None, "linked": True}
