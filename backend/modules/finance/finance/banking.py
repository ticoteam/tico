"""Bank and card feeds into the books (spec §4.3, §8.4, §9), inside the caller's transaction and with no network:
connecting a provider, taking in a transaction (from a webhook, the Events API or a backfill page), posting it once,
re-categorizing it, and reconciling an account to its statement.

Posting a feed row:
- An IO card charge is a liability: Dr expense (the card's budget line, else Other expenses; the holder as teammate,
  the counterparty as vendor) / Cr the card program's liability. Pending is the authorization: a hold. Its posted
  update settles the hold into the entry (hold_ids), so it counts once. A refund posts the other way. What a card
  used is read from these entries (store/budgets.card_used), reversals and replacements at their own dates.
- Money moving between two of our accounts (paying the card bill, a sweep to savings) is one transfer entry for both
  rows, posted when the second side is seen.
- A bank debit that pays a Finance payment posts Dr the payment's line / Cr bank and settles the payment's hold.
- A row that pays the one open bill (invoice) owing its exact amount, from a contact the counterparty names, posts to
  accounts payable (receivable) and settles it: the expense is the bill's, never posted twice.
- Otherwise the first posting rule (or the counterparty contact's default line) says where it posts; a row nothing
  covers asks (needs_category): a debit sits in Other expenses until `categorize` moves it, a credit waits as `new`.
- Pending -> posted, or an amount change, updates the row in place; a changed posted row is reversed and posted
  again, never twice. A row a done reconciliation cleared is locked."""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, cast

from ....plain_time import counted
from . import budgeting, documents, key_use, payments, posting, posting_rules, shared
from . import receipts as RCP
from .context import Ctx
from .core import dates
from .core import feeds as F
from .core import kinds as K
from .core import ledger as L
from .core import validate as V
from .core.merchant import merchant_key
from .core.errors import CONFLICT, NOT_FOUND, FinanceError, denied, invalid
from .core.org import SYSTEM
from .handlers import Plan, Result, may_write
from .store import ap as SAP
from .store import attribution as ATT
from .store import banking as SK
from .store import budgets as SB
from .store import ledger as SL
from .store import raw_totals as SR
from .store import tico

log = logging.getLogger(__name__)

NEW_EVENT, CATEGORY_EVENT, DECLINED_EVENT = "finance.feed.new", "finance.feed.needs_category", "finance.card.declined"
OTHER, BANK, CARDS, OPENING = "6900", "1000", "2100", "3900"
BOOKS_PROVIDERS = ("quickbooks", "xero")
RULE = "rule"  # _settle's answer when a posting rule posted the row
MATCH_DAYS = 5  # a transfer's two sides post within this many days of each other
# A card paid from a bank on another connection: the bank's debit posts up to a week from the card's credit.
CARD_PAY_DAYS = 7
AUTH_DAYS = 30  # an authorization's hold lasts this long without its settlement


def event(ctx: Ctx, name: str, subject: str, payload: Mapping[str, object], key: str = "") -> None:
    """A finance.* event for Tico's rules, ids only, written with the change (once per name, subject and key)."""
    SB.event(ctx.c, name, subject, key, payload, SYSTEM, ctx.at)


def _review_match(ctx: Ctx, fid: str, t: F.FeedTxn, found: str) -> None:
    """A row that may pay an open document is not posted (its document is still open, so posting it would expense it
    twice): it stays new and is asked about (needs_category). Where several documents could be the one it pays, the
    event names them (ids only) for the review."""
    payload: dict[str, object] = {"feed_id": fid}
    if found == documents.MANY:
        payload["candidates"] = documents.match_candidates(ctx, t)
    event(ctx, CATEGORY_EVENT, fid, payload)


def sync_failed(ctx: Ctx, cid: str, prior: str, why: str) -> None:
    """A bank sync that failed tells the owner what failed (spec 11: no Agent Ops in the way). `prior` is the connection's
    status before this run: only the first failure of a run is told (one finance.sync.failed event and one Tico
    notice, as budget warnings send theirs). A retry that still fails says nothing more; a run after a clean sync is
    a new run."""
    if prior == "error":
        return
    row = ctx.c.execute("SELECT name, provider FROM fin_connections WHERE id=?", (cid,)).fetchone()
    label = str(row[0]) if row and row[0] else f"the {row[1] if row else 'bank'} connection"
    event(ctx, "finance.sync.failed", cid, {"connection_id": cid}, ctx.at)
    owner = ctx.org.owner
    if not owner:
        return
    ctx.c.execute("SAVEPOINT fin_sync_notice")
    try:
        tico.notice(
            ctx.c,
            owner,
            f"Finance could not sync {label}: {why[:300]}. Tico keeps retrying on its own; "
            "this is the one notice for this failure.",
        )
        ctx.c.execute("RELEASE fin_sync_notice")
    except tico.Refused:
        ctx.c.execute("ROLLBACK TO fin_sync_notice")
        ctx.c.execute("RELEASE fin_sync_notice")


def by_code(ctx: Ctx, code: str) -> L.Account | None:
    return next((a for a in ctx.accounts.values() if a.code == code), None)


def cards_gl(ctx: Ctx) -> L.Account | None:
    """The book's credit card line, found by subtype on the lowest code. Not by CARDS (2100): on a book set up with the CI
    chart 2100 is Accrued expenses (backend/modules/finance/finance/setup.py), and the card line sits on the next free code from CARDS.
    None when the book has no card line yet."""
    lines = sorted((a for a in ctx.accounts.values() if a.subtype == "credit_card"), key=lambda a: a.code)
    return lines[0] if lines else None


def gl_account(ctx: Ctx, money: Any) -> L.Account:
    account = ctx.accounts.get(str(money["account_id"] or ""))
    if account is None:
        raise invalid("that money account has no account in the books")
    return account


def new_account(ctx: Ctx, base: str, name: str, type_: str, subtype: str, who: str, parent_id: str = "") -> L.Account:
    """The first free code from `base` (1000 → 1001, 1002...) for a provider account Tico maps, under `parent_id` when
    given."""
    taken = {a.code for a in ctx.accounts.values()}
    code = int(base)
    while str(code) in taken:
        code += 1
    made = L.Account(
        id=SL.new_id(),
        book_id=ctx.book.id,
        code=str(code),
        name=name[:120],
        type=type_,
        subtype=subtype,
        parent_id=parent_id,
    )
    L.check_account(made, ctx.accounts)
    SL.insert_account(ctx.c, made, who, ctx.at)
    ctx.changed()
    return made


# ------------------------------------------------------------------------------------------------ connecting
KEY_NOT_USABLE_NOW = key_use.KEY_NOT_USABLE_NOW
KEY_NOT_YOURS = key_use.KEY_NOT_YOURS


def require_usable_key(ctx: Ctx, who: str, credential_id: str) -> None:
    """Refuse binding a credential the requester may not use (the vault's rule, `tico.may_use_credential`). Every
    path that sets a connection's credential runs it: the connect route before its probe sends the key anywhere, and
    connection_create, which the route and the generic actions path both reach, again at approval."""
    if not tico.may_use_credential(ctx.c, who, credential_id):
        raise denied(KEY_NOT_YOURS)


def unusable_key(store: Any, row: Mapping[str, Any]) -> str:
    """Why a sync must not read this connection's credential, or "" when it may: the person or bot who made the
    connection may no longer use it (`key_use.refused`: a grant revoked, a person gone, a bot paused or archived)."""
    with store.read() as c:
        return key_use.refused(
            c,
            str(row["created_by"] or ""),
            str(row["credential_ref"] or ""),
            ident=str(row["id"]),
            provider=str(row["provider"]),
        )


def connection_create(ctx: Ctx, who: str, p: V.Payload) -> Plan:
    """Connect a bank, card or Stripe account with a stored credential the requester may use (`require_usable_key`),
    checked after the provider's own checks so a malformed request still says what is wrong with it."""
    plan = _connection_plan(ctx, who, p)
    require_usable_key(ctx, who, str(p.get("credential_id") or ""))
    return plan


def history_from(ctx: Ctx, p: V.Payload) -> str:
    """The first day a new connection reads its history from (`history_from`, YYYY-MM-DD): Jan 1 of this year when left
    out. A connection made before this setting has none in its settings and keeps reading its whole history."""
    day = V.opt_text(p, "history_from", 10) or f"{ctx.today[:4]}-01-01"
    try:
        date.fromisoformat(day)
    except ValueError:
        raise invalid("history_from is a day, YYYY-MM-DD") from None
    return day


def _connection_plan(ctx: Ctx, who: str, p: V.Payload) -> Plan:
    """Connect a Mercury account with the company's token (a Tico credential, read at use time and never copied
    here). `probe` is what finance/sync.probe read with that token just before: the accounts (last 4 only), the IO
    credit accounts and Mercury's users. Each account becomes a money account mapped to a line in the books: checking
    and savings are bank assets, IO is a credit card liability. Payments through Mercury's approval queue turn on
    only when someone other than the token's creator can approve in Mercury; Finance never falls back to direct
    send."""
    if str(p.get("provider") or "") in BOOKS_PROVIDERS:
        # A books connection is made only by its claim (books_link.finish), never as a bank connection.
        raise invalid("QuickBooks and Xero connect through POST /api/v2/finance/books/connect, not here")
    if not isinstance(p.get("probe"), dict):
        # The probe is the provider read the connect route makes with the key, outside any transaction.
        raise invalid("connect through POST /api/v2/finance/connections: it reads the provider and sends the probe")
    if V.opt_text(p, "provider", 20) == "stripe":
        from . import stripe_sync  # lazy: it imports this module

        return stripe_sync.connection_create(ctx, who, p)
    if V.opt_text(p, "provider", 20) == "brex":
        from . import brex_sync  # lazy: it imports this module

        return brex_sync.connection_create(ctx, who, p)
    V.only(
        p,
        (
            "provider",
            "credential_id",
            "name",
            "probe",
            "approver_email",
            "token_creator_email",
            "server_ip",
            "history_from",
        ),
    )
    V.choice(p, "provider", ("mercury",))
    cred = V.text(p, "credential_id", 120)
    if any(
        str(r["credential_ref"] or "") == cred and str(r["status"]) != "disconnected" for r in SK.connections(ctx.c)
    ):
        raise FinanceError(CONFLICT, "that credential is already connected")
    probe = V.obj(p.get("probe"), "probe")
    # A company with no IO card lists no credit account (and one with only IO no bank account): either may be empty.
    accounts = [V.obj(a, "an account") for a in V.opt_items(probe.get("accounts"), "probe.accounts")]
    credit = [V.obj(a, "a credit account") for a in V.opt_items(probe.get("credit"), "probe.credit")]
    if not accounts and not credit:
        raise invalid("the token sees no Mercury accounts")
    approver = (V.opt_text(p, "approver_email", 200) or "").strip().lower()
    creator = (V.opt_text(p, "token_creator_email", 200) or "").strip().lower()
    users: object = probe.get("users")
    emails = (
        {str(V.obj(u, "a user").get("email") or "").lower() for u in V.opt_items(users, "users")}
        if users is not None
        else None
    )
    if not approver:
        note = "name a Mercury user other than the token's creator to approve payments in Mercury"
    elif approver == creator:
        note = "Mercury needs the approver to be someone other than the token's creator"
    elif emails is not None and approver not in emails:
        note = "that approver is not a user in this Mercury account"
    else:
        note = ""
    settings = {
        "approval_eligible": not note,
        "payments_enabled": not note,
        "approval_note": note or None,
        "approver_email": approver or None,
        "egress_ip": V.opt_text(p, "server_ip", 64) or probe.get("egress_ip") or None,
        "history_from": history_from(ctx, p),
    }
    name = V.opt_text(p, "name", 120) or "Mercury"

    def apply(aid: str) -> Result:
        cid = SK.insert(
            ctx.c,
            "fin_connections",
            {
                "provider": "mercury",
                "purpose": "bank",
                "credential_ref": cred,
                "status": "active",
                "name": name,
                "settings": SK.dump(settings),
                "next_sync_at": ctx.at,
                "created_at": ctx.at,
                "created_by": who,
            },
        )
        if users is not None:
            SK.set_provider_users(ctx.c, cid, [V.obj(u, "a user") for u in V.opt_items(users, "users")], ctx.at)
        mapped: list[Result] = []
        for a in accounts:
            if str(a.get("status") or "active") not in ("active", "pending"):
                continue
            if (kept := reuse_money(ctx, cid, a)) is not None:
                mapped.append(kept)
                continue
            subtype = "savings" if "saving" in str(a.get("kind") or "").lower() else "checking"
            bank = by_code(ctx, BANK)
            used = bank is not None and any(
                str(r["account_id"]) == bank.id for r in SK.money_accounts(ctx.c, ctx.book.id)
            )
            four = str(a.get("last4") or "")[-4:]
            named = F.bare_name(a.get("name") or "Mercury", four)
            gl = (
                bank
                if bank is not None and not used
                else new_account(ctx, BANK, f"{named} ••{four}" if four else named, "asset", "bank", who)
            )
            mapped.append(new_money(ctx, cid, a, "bank", subtype, gl, who))
        for a in credit:
            if str(a.get("status") or "active") not in ("active", "pending"):
                continue
            if (kept := reuse_money(ctx, cid, a)) is not None:
                mapped.append(kept)
                continue
            if str(a.get("kind") or "").lower() == "debit":
                # A debit card program spends cash it holds: an asset with its own account, no card liability (§8.1).
                gl = new_account(ctx, BANK, f"{a.get('name') or 'Mercury'} debit card", "asset", "bank", who)
                mapped.append(new_money(ctx, cid, a, "card_program", "debit", gl, who))
                continue
            cards = cards_gl(ctx)
            gl = (
                cards
                if cards is not None
                and not any(str(r["account_id"]) == cards.id for r in SK.money_accounts(ctx.c, ctx.book.id))
                else None
            )
            if gl is None:
                gl = new_account(
                    ctx, CARDS, "Credit cards" if cards is None else "Mercury IO", "liability", "credit_card", who
                )
            mapped.append(
                new_money(ctx, cid, {**a, "name": a.get("name") or "Mercury IO"}, "card_program", "credit", gl, who)
            )
        return {
            "connection_id": cid,
            "money_accounts": mapped,
            "payments_enabled": not note,
            "approval_note": note or None,
        }

    return Plan(K.ALLOW, f"Connect Mercury ({counted(len(accounts), 'account')}, {len(credit)} credit)", apply)


def reuse_money(ctx: Ctx, cid: str, a: Mapping[str, object], provider: str = "mercury") -> Result | None:
    """A provider account already in the books (connected before, perhaps with another token for the same organization)
    is the same money account: it moves to this connection, so its history is never taken in twice."""
    m = SK.money_account_by_provider_id(ctx.c, ctx.book.id, provider, str(a.get("id") or ""))
    if m is None:
        return None
    SK.update(
        ctx.c, "fin_money_accounts", str(m["id"]), {"connection_id": cid, "status": "active", "updated_at": ctx.at}
    )
    gl = ctx.accounts.get(str(m["account_id"]))
    return {
        "money_account_id": str(m["id"]),
        "kind": str(m["kind"]),
        "account_id": str(m["account_id"]),
        "code": gl.code if gl is not None else "",
    }


def new_money(
    ctx: Ctx,
    cid: str,
    a: Mapping[str, object],
    kind: str,
    subtype: str,
    gl: L.Account,
    who: str,
    provider: str = "mercury",
) -> Result:
    current, available = a.get("current"), a.get("available")
    mid = SK.insert(
        ctx.c,
        "fin_money_accounts",
        {
            "book_id": ctx.book.id,
            "kind": kind,
            "subtype": subtype,
            "name": F.bare_name(a.get("name") or "Mercury", str(a.get("last4") or "")[-4:])[:120],
            "provider": provider,
            "connection_id": cid,
            "account_id": gl.id,
            "provider_account_id": str(a.get("id")),
            "last4": str(a.get("last4") or "")[-4:] or None,
            "holds_cash": 0 if kind == "card_program" and subtype == "credit" else 1,  # a credit program holds no cash
            "balance": current if isinstance(current, int) else None,
            "available_balance": available if isinstance(available, int) else None,
            "balance_currency": ctx.book.base_currency,
            "balance_as_of": ctx.at if isinstance(current, int) else None,
            "created_at": ctx.at,
            "created_by": who,
        },
    )
    return {"money_account_id": mid, "kind": kind, "account_id": gl.id, "code": gl.code}


def set_balance(ctx: Ctx, money_id: str, current: int | None, available: int | None, as_of: str) -> None:
    """The provider's own balance, with when it was read: what stale checks and Sources show."""
    SK.update(
        ctx.c,
        "fin_money_accounts",
        money_id,
        {"balance": current, "available_balance": available, "balance_as_of": as_of, "updated_at": ctx.at},
    )


def tidy_name(ctx: Ctx, money_id: str) -> None:
    """A money account named before names were kept bare ("Mercury Savings ••9465") loses the trailing copy of its last
    four, and so does the line made for it then ("Mercury Savings ••9465 ••9465"), only while that line still has the
    name Finance gave it (a person's rename stays)."""
    money = SK.get(ctx.c, "fin_money_accounts", money_id)
    if money is None:
        return
    name, four = str(money["name"] or ""), str(money["last4"] or "")
    bare = F.bare_name(name, four)
    if bare == name:
        return
    SK.update(ctx.c, "fin_money_accounts", money_id, {"name": bare, "updated_at": ctx.at})
    line = ctx.accounts.get(str(money["account_id"] or ""))
    if line is not None and line.name == f"{name} ••{four}":
        SL.update_account(ctx.c, replace(line, name=f"{bare} ••{four}"[:120]), ctx.at)
        ctx.changed()


# ------------------------------------------------------------------------------------------------ opening balance
def _opening_line(ctx: Ctx) -> L.Account:
    """Opening balance equity: setup makes it; an older book gets it the first time an opening balance posts."""
    found = next((a for a in ctx.accounts.values() if a.type == "equity" and a.subtype == "opening"), None)
    return found or new_account(ctx, OPENING, "Opening balance equity", "equity", "opening", SYSTEM)


def opening_amount(ctx: Ctx, money: Any, through: str) -> int:
    """What the money account's opening-balance entry put on its GL line, if it is dated through `through`."""
    entry = SK.opening_entry(ctx.c, ctx.book.id, str(money["id"]))
    if entry is None or str(entry["entry_date"]) > through:
        return 0
    gl = str(money["account_id"] or "")
    return sum(line.amount for _, line in SL.entry_lines(ctx.c, str(entry["id"])) if line.account_id == gl)


def set_opening(ctx: Ctx, money: Any, amount: int, day: str) -> str | None:
    """Make the money account's one opening-balance entry say `amount` on `day` (Dr/Cr its GL line against Opening
    balance equity). Unchanged: nothing. Changed: the old entry is reversed and the new one posted, each on an open
    day (a closed month keeps its meaning). The live entry's id, or None when the opening is 0."""
    gl = gl_account(ctx, money)
    day = _opening_day(ctx, day)
    prior = SK.opening_entry(ctx.c, ctx.book.id, str(money["id"]))
    if prior is not None:
        moved = sum(line.amount for _, line in SL.entry_lines(ctx.c, str(prior["id"])) if line.account_id == gl.id)
        dated = str(prior["entry_date"])
        if moved == amount and (dated == day or SL.closed_on(ctx.c, ctx.book.id, day)):
            return str(prior["id"])
        posting.reverse(ctx, str(prior["id"]), day=open_day(ctx, dated), memo="Opening balance changed", by=SYSTEM)
    if amount == 0:
        return None
    mid = str(money["id"])
    # Each repost is a new source id (fresh_source): a repost under the same timestamp as an earlier reversed entry
    # would otherwise be deduplicated onto it, and the opening would not post at all.
    source_id = fresh_source(ctx, "sync", f"opening:{mid}")
    done = posting.post_entry(
        ctx.c,
        {
            "date": open_day(ctx, day),
            "source": "sync",
            "source_id": source_id,
            "memo": f"Opening balance: {money['name']}"[:200],
            "lines": [feed_line(gl.id, amount), feed_line(_opening_line(ctx).id, -amount)],
        },
        at=ctx.at,
    )
    return str(done["entry_id"])


def _term(ctx: Ctx, money: Any) -> int:
    """What the opening nets out of the balance: the settled rows the books carry (uncovered_total: not covered history,
    not ignored, unposted rows included, since they will post), plus what live raw totals put on the money account's GL
    line. The line's raw movement counts once, against the lowest-id money account on that line."""
    book, gl = ctx.book.id, str(money["account_id"] or "")
    moved = SR.line_movement(ctx.c, book, gl) if gl and SK.money_on_line(ctx.c, book, gl) == str(money["id"]) else 0
    return SK.uncovered_total(ctx.c, str(money["id"]), str(money["kind"])) + moved


def opening_terms(ctx: Ctx) -> dict[str, int]:
    """Every money account's _term now. A change that moves rows into or out of the books without a bank movement takes
    these before and after (shift_openings). A mirrored book has no opening, so none."""
    if ctx.book.mode == "mirror":
        return {}
    return {str(account["id"]): _term(ctx, account) for account in SK.money_accounts(ctx.c, ctx.book.id)}


def opening_figure(ctx: Ctx, money: Any, balance: int) -> int:
    """The opening that makes the money account's GL line equal the provider's `balance` when the books carry every row
    the balance holds: the balance less _term. Covered history and ignored rows are in the balance and not in _term, so
    the opening carries them."""
    return balance - _term(ctx, money)


def _natural_day(ctx: Ctx, money: Any) -> str:
    """The day before the account's first row the balance holds (covered history counts). With none: the day before its
    connection's `history_from` when its history is cut there (every row from that day on comes after the opening, so
    none is netted into it as one the balance already held), else today. set_opening caps it before the first raw-totals
    month."""
    _, first = SK.settled_total(ctx.c, str(money["id"]), str(money["kind"]))
    if first:
        return (dates.day(first) - timedelta(days=1)).isoformat()
    return _cut_day(ctx, money) or ctx.today


def _cut_day(ctx: Ctx, money: Any) -> str:
    """The day before the connection's `history_from` ("" when its history is not cut): the latest day an opening of a
    cut history is dated, as every row it takes in is from `history_from` on."""
    cut = str(_conn_settings(ctx, money).get("history_from") or "")
    return (dates.day(cut) - timedelta(days=1)).isoformat() if cut else ""


def open_at(ctx: Ctx, money: Any, balance: int) -> str | None:
    """Make the money account's opening entry say what `balance` implies (opening_figure). Dated the natural day, or the
    existing entry's day when that is earlier: an opening moves earlier for an earlier row, never later on its own (a
    later day would repost it on every pass)."""
    prior = SK.opening_entry(ctx.c, ctx.book.id, str(money["id"]))
    day = _natural_day(ctx, money)
    if prior is not None:
        day = min(day, str(prior["entry_date"]))
    return set_opening(ctx, money, opening_figure(ctx, money, balance), day)


def opening_balance(ctx: Ctx, money_id: str) -> str | None:
    """After a backfill: the opening that makes the GL line equal the provider's balance (opening_figure), dated the day
    before the first settled row (today with none). Idempotent per money account; a later backfill that reaches further
    back adjusts the one entry. Nothing without a balance or a GL line."""
    money = SK.get(ctx.c, "fin_money_accounts", money_id)
    if money is None or money["balance"] is None or not money["account_id"]:
        return None
    return open_at(ctx, money, int(money["balance"]))


def _opening_day(ctx: Ctx, day: str) -> str:
    """An opening balance posts before the first raw-totals month, never inside one: a posting there is refused (§4.1),
    and the raw totals already carry what happened from that month on."""
    span = SR.live_span(ctx.c, ctx.book.id)
    if span is None:
        return day
    return min(day, (dates.day(f"{span[0]}-01") - timedelta(days=1)).isoformat())


def covered_day(ctx: Ctx, day: str) -> bool:
    """Whether a settled row dated `day` is covered history (spec §4.1): its month is the latest one holding raw totals
    or an earlier one. Covered rows post nowhere and still count toward reconciling the bank."""
    span = SR.live_span(ctx.c, ctx.book.id)
    return span is not None and day[:7] <= span[1]


def _conn_settings(ctx: Ctx, money: Any) -> dict[str, Any]:
    conn = SK.get(ctx.c, "fin_connections", str(money["connection_id"])) if money["connection_id"] else None
    return dict(SK.loads(conn["settings"])) if conn is not None else {}


def _backfilled(ctx: Ctx, money: Any) -> bool:
    """Whether the money account's connection has finished its backfill (its first opening balance is due then)."""
    return bool(_conn_settings(ctx, money).get("backfilled"))


def _opened(ctx: Ctx, money: Any) -> bool:
    """Whether the money account's first opening was made once its backfill finished (`opened` in the connection's
    settings; a connection from before that list: whether it has a live opening entry, so one an older pass brought to
    0 and reversed is made again from the balance, once)."""
    conf = _conn_settings(ctx, money)
    if "opened" in conf:
        return str(money["id"]) in conf["opened"]
    return SK.opening_entry(ctx.c, ctx.book.id, str(money["id"])) is not None


def mark_opened(ctx: Ctx, connection_id: str, money_ids: Sequence[str]) -> None:
    """Record these money accounts' first opening as made, and when (with every account an older connection had
    opened): a row Mercury had posted by then is in the balance that opening read."""
    conn = SK.get(ctx.c, "fin_connections", connection_id)
    if conn is None:
        return
    conf = dict(SK.loads(conn["settings"]))
    had = conf.get("opened")
    if had is None:
        had = [
            str(m["id"])
            for m in SK.money_accounts(ctx.c, ctx.book.id)
            if str(m["connection_id"] or "") == connection_id and SK.opening_entry(ctx.c, ctx.book.id, str(m["id"]))
        ]
    conf["opened"] = sorted({*had, *money_ids})
    conf["opened_at"] = {**dict(conf.get("opened_at") or {}), **{m: ctx.at for m in money_ids}}
    SK.update(ctx.c, "fin_connections", connection_id, {"settings": SK.dump(conf)})


def refresh_opening(ctx: Ctx, money_id: str) -> None:
    """While the money account's backfill is unfinished, its opening is the balance the pass read less the rows so far
    (opening_figure), at the end of each pass: a partial backfill's pages are not final, so nothing else is trusted yet.
    Once the backfill has finished the opening never reads the balance again: it moves by what changed (shift_openings,
    _before_opening), so a gap the bank has and the feed does not stays a difference for reconciliation. A Stripe
    opening is the balance its backfill read, moved the same way after that."""
    money = SK.get(ctx.c, "fin_money_accounts", money_id)
    if money is None or money["balance"] is None or not money["account_id"] or str(money["kind"]) == "stripe":
        return
    if _backfilled(ctx, money):
        # Its first opening never made (no balance read when the backfill ended): made now, once, from this pass.
        if not _opened(ctx, money):
            open_at(ctx, money, int(money["balance"]))
            mark_opened(ctx, str(money["connection_id"]), [money_id])
        return
    if SK.opening_entry(ctx.c, ctx.book.id, money_id) is None:
        return
    open_at(ctx, money, int(money["balance"]))


def _before_opening(ctx: Ctx, money: Any, t: F.FeedTxn) -> None:
    """A settled row first seen after the opening was made that the balance it read already held (Mercury posted it by
    then; with no time kept, one dated on or before the opening's day): the opening gives it back and
    moves before it if need be. History arriving late and out of order (through the Events API) counts whatever its
    date. A later row needs nothing: the balance moved with it, and so does the opening's figure. Only a first sighting
    counts (a pending row that settles moved the balance after the opening). An opening at 0 (no entry) still moves."""
    entry = SK.opening_entry(ctx.c, ctx.book.id, str(money["id"]))
    ended = str(dict(_conn_settings(ctx, money).get("opened_at") or {}).get(str(money["id"])) or "")
    if entry is None and not ended:
        return
    seen = str(t.raw.get("postedAt") or t.raw.get("createdAt") or "")
    if not (seen <= ended if ended and seen else entry is not None and t.txn_date <= str(entry["entry_date"])):
        return
    earlier = (dates.day(t.txn_date) - timedelta(days=1)).isoformat()
    if entry is None:
        # An opening brought to 0 kept no day: a cut history's comes back no later than the day before history_from,
        # where it was, so late rows give the same day in any order.
        set_opening(ctx, money, -t.amount, min(earlier, _cut_day(ctx, money) or earlier))
        return
    dated = str(entry["entry_date"])
    set_opening(ctx, money, opening_amount(ctx, money, dated) - t.amount, min(dated, earlier))


def shift_openings(ctx: Ctx, before: Mapping[str, int]) -> None:
    """Move each money account's opening by what a change moved out of (or into) its terms, `before` being opening_terms
    as it stood before the change: the difference, with no balance read. An opening that did not exist yet is made from
    the difference once its backfill has finished. Every opening also stays before the first raw-totals month
    (set_opening caps it)."""
    for account in SK.money_accounts(ctx.c, ctx.book.id):
        money_id = str(account["id"])
        if money_id not in before or not account["account_id"]:
            continue
        step = before[money_id] - _term(ctx, account)
        entry = SK.opening_entry(ctx.c, ctx.book.id, money_id)
        if entry is None:
            if step and _backfilled(ctx, account):
                set_opening(ctx, account, step, _natural_day(ctx, account))
            continue
        set_opening(ctx, account, opening_amount(ctx, account, "9999-12-31") + step, str(entry["entry_date"]))


def flip_unposted(ctx: Ctx, money_ids: Sequence[str]) -> None:
    """Brex's cash sign found inverted (brex_sync._sign_check): every unposted row on these money accounts takes the opposite
    sign, and each account's opening is made again from its balance (open_at), since the books carried the wrong sign until
    now. The balance is the one this pass read (money.balance)."""
    for mid in money_ids:
        for row in SK.unposted_rows(ctx.c, mid):
            SK.update(ctx.c, "fin_feed_txns", str(row["id"]), {"amount": -int(row["amount"]), "updated_at": ctx.at})
        money = SK.get(ctx.c, "fin_money_accounts", mid)
        if money is not None and money["balance"] is not None and money["account_id"]:
            open_at(ctx, money, int(money["balance"]))


def settle_waiting(ctx: Ctx, money_ids: Sequence[str]) -> None:
    """Once Brex's sign is checked (brex_sync): the rows that waited unposted post now, the cash rows and the card payments'
    sides (F.BREX_CARD_PAYMENTS). Each is read again before it settles: an earlier one may have posted it as its other side."""
    for mid in money_ids:
        money = SK.get(ctx.c, "fin_money_accounts", mid)
        if money is None:
            continue
        for row in SK.unposted_rows(ctx.c, mid):
            if str(money["kind"]) == "card_program" and str(row["kind"]) not in F.BREX_CARD_PAYMENTS:
                continue
            fresh = SK.get(ctx.c, "fin_feed_txns", str(row["id"]))
            if fresh is None or fresh["entry_id"] or str(fresh["status"]) != "new":
                continue
            _settle(ctx, fresh, money, None, _txn_of(fresh))


def refresh_connection_openings(ctx: Ctx, connection_id: str) -> None:
    """At the end of a sync pass: each of the connection's money accounts' openings, against the balance the pass read
    and the rows it took in (read together, so the opening and the feed agree)."""
    for account in SK.money_accounts(ctx.c, ctx.book.id):
        if str(account["connection_id"] or "") == connection_id:
            refresh_opening(ctx, str(account["id"]))


def pair_card_payments(ctx: Ctx, connection_id: str) -> int:
    """At the end of a sync pass: card payments taken in before both sides could pair (_card_payment) pair now. Each
    unposted payment on the connection's credit card programs looks for its one bank side again, on its own connection
    and then across the book's other connections (_card_payment `across`). How many paired.
    A mirror pairs nothing: its rows wait for the provider's own entries (mirror.settle_row)."""
    if ctx.book.mode == "mirror":
        return 0
    paired = 0
    for money in SK.money_accounts(ctx.c, ctx.book.id):
        if (
            str(money["connection_id"] or "") != connection_id
            or str(money["kind"]) != "card_program"
            or str(money["subtype"]) != "credit"
        ):
            continue
        for row in SK.waiting_credits(ctx.c, str(money["id"])):
            if str(row["kind"]) in (*F.CARD_KINDS, *F.TRANSFER_KINDS) or covered_day(ctx, str(row["txn_date"])):
                continue
            paired += _card_payment(ctx, row, money, across=True)
    return paired


# ------------------------------------------------------------------------------------------------ taking in
def ingest(ctx: Ctx, connection_id: str, t: F.FeedTxn, by: str = SYSTEM) -> str | None:
    """Take in one provider transaction: insert or update its row and post what it means. The feed row id, or None
    when it is on an account this connection does not map. A replay of the same version changes nothing."""
    money = SK.money_account_by_provider(ctx.c, connection_id, t.account_id)
    if money is None:
        return None
    row = SK.feed_row(ctx.c, str(money["id"]), t.provider_id)
    if row is not None:
        have = int(row["version"])
        # A snapshot older than the row (or one with no version, like a /transactions page, once a versioned event
        # was taken in) changes nothing, and a posted row never goes back to pending.
        if (t.version and have >= t.version) or (not t.version and have > 0) or (row["entry_id"] and t.pending):
            return str(row["id"])
    card = SK.card_by_provider(ctx.c, str(money["provider"] or "mercury"), t.card_id) if t.card_id else None
    fields: dict[str, object] = {
        "txn_date": t.txn_date,
        "amount": t.amount,
        "counterparty": t.counterparty,
        "vendor_key": merchant_key(t.counterparty),
        "description": t.description,
        "pending": 1 if t.pending else 0,
        "provider_status": t.status,
        "kind": t.kind,
        "card_id": str(card["id"]) if card else None,
        "request_id": t.request_id or None,
        "raw": SK.dump(t.raw),
        "version": max(t.version, int(row["version"]) if row is not None else 0),
        "updated_at": ctx.at,
        "posted_at": t.raw.get("postedAt") if not t.pending else None,
    }
    if row is None:
        fid = SK.insert(
            ctx.c,
            "fin_feed_txns",
            {
                **fields,
                "money_account_id": str(money["id"]),
                "provider_id": t.provider_id,
                "currency": ctx.book.base_currency,
                "status": "new",
                "created_at": ctx.at,
                "created_by": by,
            },
        )
        event(ctx, NEW_EVENT, fid, {"feed_id": fid})
    else:
        fid = str(row["id"])
        if row["reconciliation_id"] and (int(row["amount"]) != t.amount or t.void or t.reversed):
            SK.update(
                ctx.c,
                "fin_feed_txns",
                fid,
                {
                    "raw": SK.dump(t.raw),
                    "provider_status": t.status,
                    "version": fields["version"],
                    "updated_at": ctx.at,
                },
            )
            event(ctx, CATEGORY_EVENT, fid, {"feed_id": fid, "why": "changed after it was reconciled"}, f"v{t.version}")
            return fid
        SK.update(ctx.c, "fin_feed_txns", fid, fields)
    _settle(ctx, SK.get(ctx.c, "fin_feed_txns", fid), money, card, t)
    if not t.pending and not (t.void or t.reversed) and (row is None or int(row["pending"])):
        RCP.feed_changed(ctx, fid)  # a settled row a receipt may match (receipts.py)
    if (
        row is None
        and not t.pending
        and not (t.void or t.reversed)
        and ctx.book.mode != "mirror"
        and _backfilled(ctx, money)
    ):
        # A settled row first seen now: after settling, so its status says whether the books carry it.
        if str(SK.get(ctx.c, "fin_feed_txns", fid)["status"]) not in ("covered", "ignored"):
            _before_opening(ctx, money, t)
    return fid


def settle_taken_in(ctx: Ctx, fid: str, money: Any, t: F.FeedTxn) -> None:
    """A settled row a statement upload put in: announced and settled as ingest does a row first seen (statement_upload.py),
    so payments, documents, refunds, posting rules and attribution apply to it as to a synced row. On a connected account
    whose backfill is done, its opening moves for it (_before_opening)."""
    event(ctx, NEW_EVENT, fid, {"feed_id": fid})
    _settle(ctx, SK.get(ctx.c, "fin_feed_txns", fid), money, None, t)
    if ctx.book.mode != "mirror" and _backfilled(ctx, money):
        if str(SK.get(ctx.c, "fin_feed_txns", fid)["status"]) not in ("covered", "ignored"):
            _before_opening(ctx, money, t)


def unsettle_uploaded(ctx: Ctx, row: Any, memo: str) -> None:
    """A statement upload's row leaving the books (statement_upload.statement_undo): its hold is released and its entry
    reversed, as undo does for a canceled row, with `memo` on the reversal."""
    if row["hold_id"]:
        budgeting.release(ctx, str(row["hold_id"]))
        SB.void_settled(ctx.c, str(row["hold_id"]), ctx.at)
    if row["entry_id"]:
        unpost_row(ctx, row, memo)


def settle_again(ctx: Ctx, feed_ids: Sequence[str]) -> None:
    """Rows another row's removal left unposted (the other side of a transfer or card payment an undone upload's row
    shared an entry with): each still waiting settles again, as a sync would settle it, so it posts on its own."""
    for fid in feed_ids:
        row = SK.get(ctx.c, "fin_feed_txns", fid)
        if row is None or row["entry_id"] or str(row["status"]) != "new" or int(row["pending"]):
            continue
        money = SK.get(ctx.c, "fin_money_accounts", str(row["money_account_id"]))
        card = SK.get(ctx.c, "fin_cards", str(row["card_id"])) if row["card_id"] else None
        if money is not None:
            _settle(ctx, row, money, card, _txn_of(row))


def _txn_of(row: Any) -> F.FeedTxn:
    """A stored feed row as the provider transaction it came from, to settle it again."""
    return F.FeedTxn(
        provider_id=str(row["provider_id"]),
        account_id="",
        amount=int(row["amount"]),
        txn_date=str(row["txn_date"]),
        status=F.POSTED,
        kind=str(row["kind"]),
        counterparty=str(row["counterparty"]),
        description=str(row["description"]),
        card_id=str(row["card_id"] or ""),
        request_id=str(row["request_id"] or ""),
        note=str(SK.loads(row["raw"]).get("note") or "")[:500],
        version=int(row["version"]),
        raw=SK.loads(row["raw"]),
    )


def refresh_covered(ctx: Ctx, before: Mapping[str, int]) -> None:
    """Keep covered history (spec §4.1) in step with the raw-totals months. A settled row without an entry, dated on or
    before the latest such month, becomes `covered`: out of the review queues, posted nowhere, still counted by
    reconciliation. A covered row that a reversal uncovers settles now, as if it had just arrived. `before` is
    opening_terms as the raw-totals change found them: the openings move by what it moved (no bank movement came with it)."""
    for row in SK.open_feed_rows(ctx.c, ctx.book.id):
        covered = covered_day(ctx, str(row["txn_date"]))
        if covered and row["status"] == "new":
            SK.update(ctx.c, "fin_feed_txns", str(row["id"]), {"status": "covered", "updated_at": ctx.at})
        elif not covered and row["status"] == "covered":
            SK.update(ctx.c, "fin_feed_txns", str(row["id"]), {"status": "new", "updated_at": ctx.at})
            money = SK.get(ctx.c, "fin_money_accounts", str(row["money_account_id"]))
            card = SK.get(ctx.c, "fin_cards", str(row["card_id"])) if row["card_id"] else None
            fresh = SK.get(ctx.c, "fin_feed_txns", str(row["id"]))  # whole, `raw` with it: the provider's record
            _settle(ctx, fresh, money, card, _txn_of(fresh))
    shift_openings(ctx, before)


def _settle(ctx: Ctx, row: Any, money: Any, card: Any, t: F.FeedTxn) -> str | None:
    """Post what a settled (or pending, voided, reversed) row means, the way a new row is taken in. RULE when a posting
    rule posted it (posting_rules.post_feed, or card_lines for a card Tico issued), else None."""
    fid = str(row["id"])
    if ctx.book.mode == "mirror":
        from .mirror import settle_row

        if not (t.pending or t.void or t.reversed):
            _canceled_debit(ctx, money, fid, t)  # a mirror's Mercury can still pay: the same ask, then mirror it
        settle_row(ctx, row, money, t)
        return
    program = str(money["kind"]) == "card_program"
    if t.void or t.reversed:
        undo(ctx, row)
        if card is not None and t.status in ("failed", "blocked"):
            event(ctx, DECLINED_EVENT, str(card["id"]), {"card_id": str(card["id"]), "feed_id": fid}, fid)
        status = "returned" if t.reversed else "failed"
        if t.request_id:
            payments.feed_failed(ctx, t.request_id, status)
        elif t.amount < 0 and SK.direct_payment(ctx.c, t.provider_id) is not None:
            # A direct send has no request: its Mercury transaction id is its key, so a voided bank row ends it here
            # (its hold released), as an approval request's voided row does.
            payments.feed_failed(ctx, t.provider_id, status)
        return
    if t.pending:
        if program and card is not None and t.amount < 0:
            _card_hold(ctx, row, card, -t.amount)
        return
    if _awaiting_sign(ctx, money):
        return  # a Brex cash row waits, stored and unposted, until its connection's sign is checked (brex_sync)
    if covered_day(ctx, t.txn_date):  # covered history (§4.1): no route posts it, Stripe, card or Gateway alike
        if row["entry_id"]:
            unpost_row(ctx, row, "its month holds raw totals")
        if row["hold_id"]:  # a hold made while the row was pending: the row posts nothing, so the hold goes with it
            budgeting.release(ctx, str(row["hold_id"]))
            SB.void_settled(ctx.c, str(row["hold_id"]), ctx.at)
            SK.update(ctx.c, "fin_feed_txns", fid, {"hold_id": None, "updated_at": ctx.at})
        if str(row["status"]) != "ignored":
            SK.update(
                ctx.c,
                "fin_feed_txns",
                fid,
                {"status": "covered", "entry_id": None, "entry_line_id": None, "updated_at": ctx.at},
            )
        return
    if str(money["kind"]) == "stripe":  # a Stripe row posts once and never changes: stripe_post settles or waits
        from . import stripe_post  # lazy: it posts through this module's helpers

        stripe_post.settle(ctx, row, money, t)
        return
    if row["entry_id"]:
        if _unchanged(ctx, row, money):
            return
        unpost_row(ctx, row, "the bank changed this transaction")
        row = SK.get(ctx.c, "fin_feed_txns", fid)
    if str(row["status"]) == "ignored":
        return
    if _canceled_debit(ctx, money, fid, t):
        return  # the payment stays canceled and its bill stays open (payment_ended reopened it); nothing pays
    gl = gl_account(ctx, money)
    pay = SK.payment_by_request(ctx.c, t.request_id) if t.request_id else None
    if pay is None and t.amount < 0:
        pay = SK.direct_payment(ctx.c, t.provider_id) or _marked(ctx, money, t)
    if pay is not None and t.amount < 0:
        tags = cast(dict[str, str], SK.loads(pay["tags"]))
        rec = SK.get(ctx.c, "fin_recipients", str(pay["recipient_id"]))
        vendor = payments.vendor_of(rec) if rec is not None else t.counterparty
        entry = post_row(
            ctx,
            fid,
            t,
            [feed_line(str(pay["account_id"]), -t.amount, tags, vendor)],
            gl.id,
            [str(pay["hold_id"])] if pay["hold_id"] else [],
        )
        mark_posted(ctx, [fid], entry)
        payments.feed_settled(ctx, pay, fid)
        return
    if t.kind in F.TRANSFER_KINDS:
        other = _counterpart(ctx, row, money)
        if other is not None:
            transfer(ctx, row, money, other)
        return  # one side of a move between our accounts: it posts when the other side arrives
    if str(money["provider"] or "") == "brex" and t.kind in F.BREX_CARD_PAYMENTS:
        _brex_payment(ctx, row, money, t)  # a Brex card payment: one transfer to the card liability, never an expense
        return
    if program and card is not None:
        # A charge or refund on a card Tico issued posts against the card liability: to the line a posting rule picks,
        # else the card's budget line, tagged with its holder either way.
        # A charge paying an entered bill goes to AP instead (the bill already took the expense); the card's use and
        # hold work the same either way.
        if t.amount > 0:
            from . import refunds  # lazy: a refund reverses its original through this module's helpers

            if refunds.settle(ctx, row, money, t, card):
                return
        account, tags = card_line(ctx, card)
        found = documents.match_feed(ctx, row, t) if t.amount < 0 else None
        if isinstance(found, str):  # it may pay a bill past what was looked at, or one of several: a person links it
            _review_match(ctx, fid, t, found)
            return
        if found is not None:
            lines = [
                feed_line(
                    documents.control(ctx, "bill").id,
                    -t.amount,
                    {},
                    str(found[1][f"{documents.CONTACT_OF['bill']}_id"]),
                )
            ]
            ask = ruled = False
        else:
            lines, ask, ruled = posting_rules.card_lines(ctx, row, money, account, tags)
        holds = [str(row["hold_id"])] if row["hold_id"] and t.amount < 0 else []
        entry = post_row(ctx, fid, t, lines, gl.id, holds)
        mark_posted(ctx, [fid], entry)
        card_used(ctx, row, -t.amount, entry)
        if found is not None:
            documents.feed_paid(ctx, row, found[0], found[1], entry)
        if ask:
            event(ctx, CATEGORY_EVENT, fid, {"feed_id": fid})
        return RULE if ruled else None
    # Anything else: a payment marked paid from this account, else the one open bill or invoice it pays, else the
    # first posting rule (or the counterparty's default line), else a debit posts to Other expenses and a credit
    # waits, and a person is asked (needs_category).
    if t.amount > 0:
        from . import stripe_post  # a deposit may be the transfer of a Stripe payout

        if stripe_post.bank_deposit(ctx, row, money, t):
            return
    expected = documents.expected_match(ctx, row, money, t)
    if expected:
        if expected == documents.ASK:  # it may pay one of several marked payments: it stays new, a person picks
            event(ctx, CATEGORY_EVENT, fid, {"feed_id": fid})
        return  # the bank row of a payment marked paid from this account: linked, posted once
    if t.amount < 0 and str(money["kind"]) == "bank":
        from . import topups  # lazy: topups posts through this module's helpers

        waiting = topups.waiting_for(ctx, money, t)
        if len(waiting) == 1:  # the Gateway top-up this payment made: the row takes its entry, cash posts once
            mark_posted(ctx, [fid], waiting[0])
            return
        if waiting:  # several could be it: a person picks
            event(ctx, CATEGORY_EVENT, fid, {"feed_id": fid})
            return
    found = documents.match_feed(ctx, row, t)
    if isinstance(found, str):  # it may pay a document past what was looked at, or one of several: a person links it
        _review_match(ctx, fid, t, found)
        return
    if found is not None:
        kind, doc = found
        entry = post_row(
            ctx,
            fid,
            t,
            [feed_line(documents.control(ctx, kind).id, -t.amount, {}, str(doc[f"{documents.CONTACT_OF[kind]}_id"]))],
            gl.id,
            [],
        )
        mark_posted(ctx, [fid], entry)
        documents.feed_paid(ctx, row, kind, doc, entry)
        return
    if t.amount > 0:  # after the invoice match above: a money-in row that refunds a money-out row
        from . import refunds  # lazy: as above

        if refunds.settle(ctx, row, money, t, None):
            return
    if posting_rules.post_feed(ctx, row, money, t, gl.id):
        return RULE
    # Nothing above decided it (a rule, a bill, a top-up...): it may be one side of a card payment (_card_payment). Here,
    # after those, so the bank side gets the same decision whichever side comes first.
    if card is None and t.kind not in F.CARD_KINDS and not t.request_id and _card_payment(ctx, row, money):
        return
    if t.amount < 0:
        spend = by_code(ctx, OTHER)
        if spend is not None:
            entry = post_row(ctx, fid, t, [feed_line(spend.id, -t.amount, {}, t.counterparty)], gl.id, [])
            mark_posted(ctx, [fid], entry)
    event(ctx, CATEGORY_EVENT, fid, {"feed_id": fid})


def _sign_unchecked(ctx: Ctx, money: Any) -> bool:
    """Whether the money account's connection has not checked its cash amounts' sign yet (brex_sync._sign_check)."""
    return str(_conn_settings(ctx, money).get("sign") or "") == "unverified"


def _awaiting_sign(ctx: Ctx, money: Any) -> bool:
    """A Brex cash row waits, stored and unposted, until its connection's sign is checked: Brex's amounts are not trusted
    before a balance has agreed with them. Card rows never wait: their direction comes from their type."""
    return str(money["provider"] or "") == "brex" and str(money["kind"]) == "bank" and _sign_unchecked(ctx, money)


def _brex_payment(ctx: Ctx, row: Any, money: Any, t: F.FeedTxn) -> None:
    """A Brex card payment (F.BREX_CARD_PAYMENTS): the bank's CARD_COLLECTION debit and the card's COLLECTION credit are one
    transfer from the bank to the card liability, whichever arrives first, and never an expense. The bank side pairs with its
    card side when that is in; else it posts alone (_card_payment_alone), so a card side Brex does not show never holds it
    back, and the card side joins that entry when it arrives. A card side waits while the sign is unchecked (its bank side is
    not posted yet). Several candidates: a person picks."""
    fid = str(row["id"])
    bank_side = str(money["kind"]) == "bank" and t.amount < 0
    card_side = str(money["kind"]) == "card_program" and t.amount > 0
    if not (bank_side or card_side):
        event(ctx, CATEGORY_EVENT, fid, {"feed_id": fid, "why": "not the side of a card payment"}, "shape")
        return
    if card_side and _sign_unchecked(ctx, money):
        return
    conn = str(money["connection_id"] or "")
    accounts = [m for m in SK.money_accounts(ctx.c, ctx.book.id) if conn and str(m["connection_id"] or "") == conn]
    want = "card_program" if bank_side else "bank"
    others = [
        str(m["id"]) for m in accounts if str(m["kind"]) == want and (not bank_side or str(m["subtype"]) == "credit")
    ]
    partner = F.BREX_COLLECTION if bank_side else F.BREX_CASH_CARD_PAYMENT
    day = dates.day(str(row["txn_date"]))
    start, end = (day - timedelta(days=MATCH_DAYS)).isoformat(), (day + timedelta(days=MATCH_DAYS)).isoformat()
    found = [
        r
        for r in SK.transfer_candidates(ctx.c, others, -int(row["amount"]), start, end)
        if str(r["kind"]) == partner and not r["card_id"] and not r["request_id"]
    ]
    if len(found) > 1:
        event(ctx, CATEGORY_EVENT, fid, {"feed_id": fid, "why": "several possible card payments"}, "ambiguous")
        return
    if found and found[0]["entry_id"] is None:
        transfer(ctx, row, money, found[0])
        return
    if found and card_side and len(SK.rows_of_entry(ctx.c, str(found[0]["entry_id"]))) == 1:
        mark_posted(ctx, [fid], str(found[0]["entry_id"]))  # the bank side posted alone: this side joins its entry
        return
    if found:
        event(ctx, CATEGORY_EVENT, fid, {"feed_id": fid, "why": "its other side is posted with other rows"}, "shared")
        return
    if bank_side:
        _card_payment_alone(ctx, row, money, conn)
        return
    event(ctx, CATEGORY_EVENT, fid, {"feed_id": fid, "why": "waiting for its bank side"}, "waiting")


def _card_payment_alone(ctx: Ctx, row: Any, money: Any, conn: str) -> None:
    """A bank side with no card side in sight: one entry, Dr the card liability, Cr the bank. The card side, when Brex shows
    it, joins this entry (_brex_payment), so the payment is never counted twice."""
    fid = str(row["id"])
    card = next(
        (
            m
            for m in SK.money_accounts(ctx.c, ctx.book.id)
            if conn
            and str(m["connection_id"] or "") == conn
            and str(m["kind"]) == "card_program"
            and str(m["subtype"]) == "credit"
        ),
        None,
    )
    if card is None:
        event(ctx, CATEGORY_EVENT, fid, {"feed_id": fid, "why": "no card program to pay"}, "no_card")
        return
    amount = int(row["amount"])
    done = posting.post_entry(
        ctx.c,
        {
            "date": open_day(ctx, str(row["txn_date"])),
            "source": "bank",
            "source_id": fresh_source(ctx, "bank", f"transfer:{fid}"),
            "memo": f"Card payment: {money['name']}"[:200],
            "lines": [feed_line(gl_account(ctx, money).id, amount), feed_line(gl_account(ctx, card).id, -amount)],
        },
        at=ctx.at,
    )
    if not done.get("posted"):
        raise FinanceError(CONFLICT, f"feed row {fid} did not post")
    mark_posted(ctx, [fid], str(done["entry_id"]))


def _canceled(ctx: Ctx, money: Any, t: F.FeedTxn) -> Any:
    """A canceled payment whose key (`tico:<key>`) this debit shows (in `note` or `externalMemo`), at the same amount
    from the same account: Mercury sent what Finance had canceled. None when no such payment."""
    shown = f"{t.note} {t.raw.get('externalMemo') or ''}"
    for pay in SK.payments_canceled(ctx.c, str(money["id"]), -t.amount):
        if f"{payments.NOTE}{pay['idempotency_key']}" in shown:
            return pay
    return None


def _canceled_debit(ctx: Ctx, money: Any, fid: str, t: F.FeedTxn) -> bool:
    """A debit that carries a canceled payment's key: Mercury sent what Finance had canceled. One Needs-you asks a
    person; nothing here pays the bill. True when the debit is one (its caller then stops the normal settlement)."""
    if t.amount >= 0:
        return False
    cut = _canceled(ctx, money, t)
    if cut is None:
        return False
    tico.needs_you(
        ctx.c,
        payments.admin_person(ctx) or ctx.org.owner,
        f"Check a bank debit for canceled payment {cut['id']}",
        f"Bank transaction {fid} carries the key of payment {cut['id']}, which Finance canceled: "
        "Mercury may have sent it after all. The payment stays canceled and its bill stays open. "
        "Check Mercury before anything else.",
        private=True,
    )
    return True


def _marked(ctx: Ctx, money: Any, t: F.FeedTxn) -> Any:
    """A payment whose send answer was lost, recognized by the `tico:<key>` its request carried, when the debit shows
    it (in `note` or `externalMemo`) at the same amount on the same account: tied to the debit's request from now."""
    shown = f"{t.note} {t.raw.get('externalMemo') or ''}"
    for pay in SK.payments_unlinked(ctx.c, str(money["id"]), -t.amount):
        if f"{payments.NOTE}{pay['idempotency_key']}" in shown:
            if t.request_id:
                SK.update(
                    ctx.c, "fin_payments", str(pay["id"]), {"provider_request_id": t.request_id, "updated_at": ctx.at}
                )
            return SK.get(ctx.c, "fin_payments", str(pay["id"]))
    return None


def payment_linked(ctx: Ctx, pay: Any) -> None:
    """A payment just tied to its Mercury request (found again after a lost send answer). A debit for that request a
    sync already took in posted as an unknown spend: it posts again as the payment (its line, tags and vendor),
    settling it and taking in its hold, once. A debit the bank already returned or failed ends the payment (its hold
    released). A reconciled one keeps its bank line: its spend moves to the payment's line (`_reclass`), which takes
    in the hold, and the payment settles on it."""
    rid = str(pay["provider_request_id"] or "")
    if not rid or str(pay["status"]) in ("settled", "failed", "canceled", "returned"):
        return
    row = SK.payment_debit(ctx.c, str(pay["money_account_id"]), rid)
    if row is None:
        return
    gone = str(row["provider_status"] or "")
    if gone in (*F.VOID, F.REVERSED):
        payments.feed_failed(ctx, rid, "returned" if gone == F.REVERSED else "failed")
        return
    if str(row["status"]) == "ignored":
        return
    if row["reconciliation_id"]:
        event(
            ctx,
            CATEGORY_EVENT,
            str(row["id"]),
            {"feed_id": str(row["id"]), "why": "its payment was found after it was reconciled"},
            f"pay:{pay['id']}",
        )
        _reclass(ctx, row, pay)
        payments.feed_settled(ctx, pay, str(row["id"]))
        return
    money = SK.get(ctx.c, "fin_money_accounts", str(row["money_account_id"]))
    if money is None:
        return
    if row["entry_id"]:
        unpost_row(ctx, row, "its payment was found")
        row = SK.get(ctx.c, "fin_feed_txns", str(row["id"]))
    t = F.FeedTxn(
        provider_id=str(row["provider_id"]),
        account_id="",
        amount=int(row["amount"]),
        txn_date=str(row["txn_date"]),
        status=F.POSTED,
        kind=str(row["kind"]),
        counterparty=str(row["counterparty"]),
        description=str(row["description"]),
        request_id=rid,
    )
    _settle(ctx, row, money, None, t)


def _reclass(ctx: Ctx, row: Any, pay: Any) -> None:
    """A reconciled debit found to be a payment: its expense side moves to the payment's line, tags and vendor in an
    entry on an open day (Cr each line it hit, Dr the payment's line), never touching the reconciled bank line, and
    that entry takes in the payment's hold in the same post (so budget crossings see the final state, never the move
    and the hold both). When the debit already sits on the payment's line, tags and vendor, its own entry takes the
    hold in; when it never posted, the hold stays settled, counting, until it does."""
    hold = str(pay["hold_id"] or "")
    if not row["entry_id"]:
        if hold:
            budgeting.settle(ctx, hold, -int(row["amount"]), None)
        return
    entry_id = str(row["entry_id"])
    spent = [x for _, x in SL.entry_lines(ctx.c, entry_id) if x.role != L.MONEY_ROLE]
    account = str(pay["account_id"])
    tags = posting.with_team(ctx, cast(dict[str, str], SK.loads(pay["tags"])))
    rec = SK.get(ctx.c, "fin_recipients", str(pay["recipient_id"]))
    vendor = SAP.vendor_key(
        ctx.c, ctx.book.id, (payments.vendor_of(rec) if rec is not None else str(row["counterparty"]))[:80]
    )
    if all(x.account_id == account and dict(x.tags) == tags and x.contact_id == L.name_key(vendor) for x in spent):
        if hold:
            budgeting.settle(ctx, hold, -int(row["amount"]), entry_id)
        return
    lines: list[dict[str, object]] = [
        {"account_id": x.account_id, "amount": -x.amount, "tags": dict(x.tags), "contact_id": x.contact_id}
        for x in spent
    ]
    lines.append(feed_line(account, sum(x.amount for x in spent), tags, vendor))
    fid = str(row["id"])
    debit = SL.entry_row(ctx.c, entry_id)
    day = str(debit["entry_date"]) if debit is not None else ctx.today
    done = posting.post_entry(
        ctx.c,
        {
            "date": open_day(ctx, day),
            "source": "bank",  # where the debit sits
            "source_id": fresh_source(ctx, "bank", f"{fid}:{F.RECLASS}"),
            "memo": f"Payment {pay['id']} found after reconciling"[:200],
            "lines": lines,
        },
        hold_ids=[hold] if hold else [],
        at=ctx.at,
    )
    if not done.get("posted"):
        raise FinanceError(CONFLICT, f"feed row {fid} did not reclassify")


def card_line(ctx: Ctx, card: Any) -> tuple[str, dict[str, str]]:
    """Where a card's spend posts: its budget's expense line, else Other expenses; tagged with its holder."""
    holder = str(card["holder"])
    tags = posting.with_team(ctx, {"teammate": holder} if holder else {})  # a Brex card names no holder
    b = ctx.budgets().get(str(card["budget_id"] or ""))
    account = ctx.accounts.get(b.account_id) if b is not None and b.account_id else None
    if account is None or account.type != "expense":
        account = by_code(ctx, OTHER)
    if account is None:
        raise invalid("the books have no Other expenses line")
    return account.id, tags


def card_used(ctx: Ctx, row: Any, amount: int, entry_id: str) -> None:
    """A settled card transaction. What a card used is read from the ledger (store/budgets.card_used: every entry for
    its rows, reversals and replacements at their own dates), so the books alone decide it; its authorization hold,
    if still held, only settles here (taken in, it no longer counts)."""
    hold = SB.hold(ctx.c, str(row["hold_id"])) if row["hold_id"] else None
    if hold is not None and str(hold["status"]) == "held":
        SB.settle(ctx.c, str(hold["id"]), amount, entry_id, ctx.at)


def _card_hold(ctx: Ctx, row: Any, card: Any, amount: int) -> None:
    """An authorization: a hold against the card's budget, resized if the pending amount moves."""
    account, tags = card_line(ctx, card)
    b = ctx.budgets().get(str(card["budget_id"] or ""))
    scope: str | Mapping[str, object] = b.id if b is not None and b.active else {"account_id": account, **tags}
    until = dates.day(ctx.today) + timedelta(days=AUTH_DAYS)
    decision = budgeting.place(
        ctx,
        budget_scope=scope,
        amount=amount,
        currency=ctx.book.base_currency,
        source="card",
        source_id=str(row["id"]),
        expires_at=until.isoformat() + "T00:00:00.000000Z",
        target=f"card:{card['id']}",
    )
    if decision.hold_id and decision.hold_id != row["hold_id"]:
        # One commitment for the charge: its row, hold and authorization (and the bill it pays, once it settles one).
        commitment = str(row["commitment_id"] or "") or SL.new_id()
        SB.set_commitment(ctx.c, decision.hold_id, commitment)
        SK.update(ctx.c, "fin_feed_txns", str(row["id"]), {"hold_id": decision.hold_id, "commitment_id": commitment})
        SK.insert(
            ctx.c,
            "fin_card_auths",
            {
                "card_id": str(card["id"]),
                "provider_auth_id": str(row["provider_id"]),
                "amount": amount,
                "currency": ctx.book.base_currency,
                "merchant": str(row["counterparty"]),
                "mode": "synced",
                "decision": "approved",
                "hold_id": decision.hold_id,
                "commitment_id": commitment,
                "created_at": ctx.at,
                "created_by": SYSTEM,
            },
        )


def left_of(ctx: Ctx, row: Any) -> int:
    """A bank row's amount no payment has applied yet, signed: the part its own entry has to carry."""
    amount = int(row["amount"])
    applied = SAP.settled_from(ctx.c, "feed", str(row["id"]))
    return (1 if amount >= 0 else -1) * (abs(amount) - applied)


def feed_line(
    account_id: str, amount: int, tags: Mapping[str, str] | None = None, vendor: str = ""
) -> dict[str, object]:
    line: dict[str, object] = {"account_id": account_id, "amount": amount, "tags": dict(tags or {})}
    if vendor:
        line["contact_id"] = vendor[:80]
    return line


def provider_fee(row: Any, money: Any) -> int:
    """What the money row's provider took out of it before it arrived (a Stripe sale's fee), in cents; 0 for a bank row.
    A row's counter line is its amount plus this much, and the fee posts as its own line (provider_fee_line)."""
    from .stripe_post import fee_of

    return fee_of(row) if str(money["provider"]) == "stripe" else 0


def provider_fee_line(ctx: Ctx, row: Any, money: Any) -> dict[str, object] | None:
    """The line for provider_fee's amount, or None when the provider took none."""
    from .stripe_post import fee_line

    return fee_line(ctx, row) if str(money["provider"]) == "stripe" else None


def vendor_lines(
    ctx: Ctx, lines: Sequence[dict[str, object]], merchant: bool = False, day: str = ""
) -> list[dict[str, object]]:
    """A feed row's lines with each vendor as its one key: a counterparty that names a vendor contact (any case) is
    that contact's id, so its card rows and its bills count under one vendor (store/ap.vendor_key); a merchant with
    no contact keeps its name (posting.post keys it folded and keeps the text as its label). `merchant` (the bank and
    card feed) keys a merchant with no contact by its merchant key instead, the text as its label on `day` (_bank_vendor)."""
    keys: dict[str, str] = {}
    out: list[dict[str, object]] = []
    for line in lines:
        key = str(line.get("contact_id") or "")
        if key and key not in keys:
            keys[key] = _bank_vendor(ctx, key, day) if merchant else SAP.vendor_key(ctx.c, ctx.book.id, key)
        out.append({**line, "contact_id": keys[key]} if key else dict(line))
    return out


def _bank_vendor(ctx: Ctx, raw: str, day: str) -> str:
    """The vendor key a bank or card row's counterparty posts under: an active vendor contact's id when an alias on the
    text's name key or on its merchant key names one (in that order); else the merchant key, with the text recorded as
    its label on `day` (a strong label, so posting.post's weak label leaves it)."""
    text = raw.strip()
    if not text or SAP.is_contact(ctx.c, text):
        return raw
    mk = merchant_key(text)
    for k in dict.fromkeys([L.name_key(text), mk]):
        vendor = SAP.active_vendor_alias(ctx.c, ctx.book.id, k)
        if vendor:
            return vendor
    SL.label_vendor(ctx.c, ctx.book.id, mk, text, day or ctx.at[:10])
    return mk


def post_row(
    ctx: Ctx,
    fid: str,
    t: F.FeedTxn,
    lines: list[dict[str, object]],
    gl_id: str,
    holds: Sequence[str],
    day: str = "",
    memo: str = "",
) -> str:
    """One entry for a feed row: its other lines, then the money account's own line (`gl_id`), recorded as such
    (L.MONEY_ROLE, kept by reversals): a card's use is read from that line as it was posted, whatever account the
    card program maps to later (store/budgets.card_used). Every revision gets its own source id (`fresh_source`),
    so a repost is never deduped onto an earlier, reversed entry. `day` overrides the row's own open day; `memo`
    replaces the counterparty as the entry's memo."""
    source = "card" if t.card else "bank"
    when = day or open_day(ctx, t.txn_date)
    memo = memo[:200] if memo else (t.counterparty or t.description)[:200]
    if when != t.txn_date:  # a late item posts in an open period: its own date stays in the description (spec §4.1)
        memo = f"{memo[:160]} (dated {t.txn_date})"
    done = posting.post_entry(
        ctx.c,
        {
            "date": when,
            "source": source,
            "source_id": fresh_source(ctx, source, fid),
            "memo": memo,
            "lines": [*vendor_lines(ctx, lines, merchant=True, day=when), feed_line(gl_id, t.amount)],
        },
        hold_ids=holds,
        at=ctx.at,
        roles={len(lines): L.MONEY_ROLE},
    )
    if not done.get("posted"):
        raise FinanceError(CONFLICT, f"feed row {fid} did not post")  # never settle on an older entry
    return str(done["entry_id"])


def fresh_source(ctx: Ctx, source: str, base: str) -> str:
    """`base` for a row's first entry, then `base:<now>`, `base:<now>:2`... for each repost (a correction and a
    payment found in one sweep each get their own)."""
    sid, n = base, 1
    while SL.entry_by_source(ctx.c, ctx.book.id, source, sid) is not None:
        n += 1
        sid = f"{base}:{ctx.at}" if n == 2 else f"{base}:{ctx.at}:{n - 1}"
    return sid


def open_day(ctx: Ctx, day: str) -> str:
    """Where a dated item posts: its own day, or today when that day is in a closed period (§4.1: late items post in
    the current open period, so a closed month keeps its meaning)."""
    return ctx.today if SL.closed_on(ctx.c, ctx.book.id, day) else day


def _combined_row(ctx: Ctx, row: Any) -> bool:
    """Whether the row's entry is the one it posted for several payments marked paid (settled from it, on it)."""
    return (
        len(
            [
                s
                for s in SAP.settlements_by_entry(ctx.c, str(row["entry_id"]))
                if str(s["from_kind"]) == "feed" and str(s["from_id"]) == str(row["id"])
            ]
        )
        > 1
    )


def mark_posted(ctx: Ctx, ids: Sequence[str], entry_id: str) -> None:
    for fid in ids:
        SK.update(
            ctx.c,
            "fin_feed_txns",
            fid,
            {"status": "posted", "entry_id": entry_id, "entry_line_id": None, "updated_at": ctx.at},
        )


def _unchanged(ctx: Ctx, row: Any, money: Any) -> bool:
    """Whether the posted entry still says what the row says: its money line equals the amount (and, unless it is a
    transfer dated by its later side, the day matches)."""
    entry = SL.entry_row(ctx.c, str(row["entry_id"]))
    if entry is None or str(entry["status"]) != "posted":
        return False
    gl = str(money["account_id"])
    moved = sum(line.amount for _, line in SL.entry_lines(ctx.c, str(row["entry_id"])) if line.account_id == gl)
    from .topups import is_top_up  # lazy: topups posts through this module's helpers

    # A transfer's two sides, a row linked to a payment marked paid on a bill or invoice, or the bank side of a Gateway
    # top-up keep their entry's day.
    shared = (
        len(SK.rows_of_entry(ctx.c, str(row["entry_id"]))) > 1
        or str(entry["source"]) in L.DOC_SOURCES
        or is_top_up(entry)
    )
    day, posted = str(row["txn_date"]), str(entry["entry_date"])
    # A row dated in a closed period posted on a later open day (`open_day`), or one paying several documents marked
    # paid posted on its reversals' later day (`documents._post_combined`): that shift is not a change.
    same_day = posted == day or (posted > day and (SL.closed_on(ctx.c, ctx.book.id, day) or _combined_row(ctx, row)))
    return moved == int(row["amount"]) and (shared or same_day)


def unpost_row(ctx: Ctx, row: Any, memo: str) -> None:
    """Reverse a row's entry (and any reclassification of it, `_reclass`); the other side of a transfer goes back to
    waiting too."""
    entry_id = str(row["entry_id"])
    entry = SL.entry_row(ctx.c, entry_id)
    later = SL.posted_by_source_prefix(ctx.c, ctx.book.id, "bank", f"{row['id']}:{F.RECLASS}")
    for e in [entry, *later]:
        if e is not None and str(e["status"]) == "posted" and not e["reverses_id"]:
            # Its period may be closed by now: the reversal posts on an open day, as a late item does.
            posting.reverse(ctx, str(e["id"]), day=open_day(ctx, str(e["entry_date"])), memo=memo, by=SYSTEM)
    from .stripe_post import SUMMARY, SUMMARY_ENTRY  # local: stripe_post imports this module

    for r in SK.rows_of_entry(ctx.c, entry_id):
        raw = dict(SK.loads(r["raw"]))
        changes: dict[str, object] = {"status": "new", "entry_id": None, "entry_line_id": None, "updated_at": ctx.at}
        if raw.get(SUMMARY):
            # The summary is reversed, but its closed period still holds this row's amount (see store row_effects).
            raw[SUMMARY_ENTRY] = entry_id
            if str(r["id"]) == str(row["id"]):
                raw.pop(SUMMARY)  # this row leaves its summary; its own posting comes next
            changes["raw"] = SK.dump(raw)
        SK.update(ctx.c, "fin_feed_txns", str(r["id"]), changes)
        SK.unlink_transfers(ctx.c, str(r["id"]), ctx.at)
    # A bill or invoice it paid is owed again.
    documents.feed_gone(ctx, str(row["id"]), [str(e["id"]) for e in [entry, *later] if e is not None])


def _set_aside_refund(ctx: Ctx, row: Any) -> None:
    """A refund row a person moves or ignores no longer reverses its charge where that was posted, so its refund_of goes:
    the charge's left-to-refund is then right again (refunds.py)."""
    if row["refund_of"]:
        SK.update(ctx.c, "fin_feed_txns", str(row["id"]), {"refund_of": None, "updated_at": ctx.at})


def undo(ctx: Ctx, row: Any) -> None:
    """A row the provider canceled, failed or reversed: its hold is released and its entry reversed (for a card, the
    reversal gives its use back in the period it posts in, as the books do)."""
    if row["hold_id"]:
        budgeting.release(ctx, str(row["hold_id"]))
        SB.void_settled(ctx.c, str(row["hold_id"]), ctx.at)
    if row["entry_id"]:
        unpost_row(ctx, row, "the bank canceled this transaction")
    SK.update(
        ctx.c,
        "fin_feed_txns",
        str(row["id"]),
        {"status": "ignored", "entry_id": None, "entry_line_id": None, "updated_at": ctx.at},
    )


def _counterpart(ctx: Ctx, row: Any, money: Any) -> Any:
    """The other side of a move between two of our money accounts: a transfer-kind row (internal or treasury
    transfer) with the opposite amount on another of them within MATCH_DAYS, not yet posted. An ambiguous match waits
    for a person."""
    others = [str(r["id"]) for r in SK.money_accounts(ctx.c, ctx.book.id) if str(r["id"]) != str(money["id"])]
    day = dates.day(str(row["txn_date"]))
    start, end = (day - timedelta(days=MATCH_DAYS)).isoformat(), (day + timedelta(days=MATCH_DAYS)).isoformat()
    found = [
        r
        for r in SK.transfer_candidates(ctx.c, others, -int(row["amount"]), start, end)
        if str(r["kind"]) in F.TRANSFER_KINDS and not r["entry_id"] and not r["card_id"] and not r["request_id"]
    ]
    if len(found) > 1:
        # Several could be the other side: a person picks (categorize), nothing is guessed.
        event(
            ctx,
            CATEGORY_EVENT,
            str(row["id"]),
            {"feed_id": str(row["id"]), "why": "several possible transfers"},
            "ambiguous",
        )
        return None
    return found[0] if found else None


def _card_payment(ctx: Ctx, row: Any, money: Any, across: bool = False) -> bool:
    """A payment from a bank account to a credit card program (Mercury IO's autopay, or a Brex card paid from a Mercury
    bank: a plain row on each side, no transfer kind) posts as a transfer: Dr the card liability, Cr the bank. Whichever
    side comes second pairs them on its own connection (within MATCH_DAYS); a bank side on the automatic Other expenses
    default is taken back (default_debit), one posted anywhere else is not. `across` (pair_card_payments, at the end of
    the card connection's sync pass, never at ingest): a card side with no pair on its own connection looks at the
    book's other connections' banks (signs checked) within CARD_PAY_DAYS, for a debit on the automatic default only
    (an unposted debit is held for a person: bills, a top-up, a canceled payment). Exactly the opposite amount and one
    candidate each way (the debit could pay no other waiting card payment), else nothing pairs."""
    kind, amount = str(money["kind"]), int(row["amount"])
    if kind == "card_program" and str(money["subtype"]) == "credit" and amount > 0:
        want = "bank"
    elif kind == "bank" and amount < 0:
        want = "card_program"
    else:
        return False
    conn = str(money["connection_id"] or "")
    accounts = [
        m
        for m in SK.money_accounts(ctx.c, ctx.book.id)
        if str(m["kind"]) == want and (want == "bank" or str(m["subtype"]) == "credit") and m["connection_id"]
    ]
    same = [str(m["id"]) for m in accounts if conn and str(m["connection_id"]) == conn]
    found = _payment_sides(ctx, row, same, MATCH_DAYS)
    if not found and across and want == "bank" and conn:
        cross = [str(m["id"]) for m in accounts if str(m["connection_id"]) != conn and not _awaiting_sign(ctx, m)]
        found = [r for r in _payment_sides(ctx, row, cross, CARD_PAY_DAYS) if r["entry_id"]]
        if len(found) == 1 and len(_waiting_card_sides(ctx, found[0])) != 1:
            return False  # the debit could pay another waiting card payment too: a person picks
    if len(found) != 1:
        return False
    other = found[0]
    if other["entry_id"]:
        unpost_row(ctx, other, "it pays the card")
        other = SK.get(ctx.c, "fin_feed_txns", str(other["id"]))
    transfer(ctx, row, money, other)
    for fid in (str(row["id"]), str(other["id"])):
        SK.withdraw_asks(ctx.c, CATEGORY_EVENT, fid)  # an ask not yet sent on: neither side waits for a person now
    return True


def _payment_sides(ctx: Ctx, row: Any, money_ids: Sequence[str], days: int) -> list[Any]:
    """The rows on these money accounts that may be the other side of a card payment: the opposite amount within `days`,
    no card, request, card or transfer kind, and not posted, or posted on the automatic Other expenses default."""
    if not money_ids:
        return []
    day = dates.day(str(row["txn_date"]))
    start, end = (day - timedelta(days=days)).isoformat(), (day + timedelta(days=days)).isoformat()
    return [
        r
        for r in SK.transfer_candidates(ctx.c, money_ids, -int(row["amount"]), start, end)
        if str(r["kind"]) not in (*F.CARD_KINDS, *F.TRANSFER_KINDS)
        and not r["card_id"]
        and not r["request_id"]
        and (not r["entry_id"] or default_debit(ctx, r))
    ]


def _waiting_card_sides(ctx: Ctx, debit: Any) -> list[Any]:
    """The waiting card payments, on any connection's credit card program, that this bank debit could pay."""
    cards = [
        str(m["id"])
        for m in SK.money_accounts(ctx.c, ctx.book.id)
        if str(m["kind"]) == "card_program" and str(m["subtype"]) == "credit" and m["connection_id"]
    ]
    return [r for r in _payment_sides(ctx, debit, cards, CARD_PAY_DAYS) if not r["entry_id"]]


def _only_line(ctx: Ctx, row: Any, account_id: str) -> bool:
    """Whether a posted row's live entry, shared with no other row, has that line alone beside its own money line."""
    entry = SL.entry_row(ctx.c, str(row["entry_id"]))
    if entry is None or str(entry["status"]) != "posted" or len(SK.rows_of_entry(ctx.c, str(row["entry_id"]))) > 1:
        return False
    money = SK.get(ctx.c, "fin_money_accounts", str(row["money_account_id"]))
    rest = {line.account_id for _, line in SL.entry_lines(ctx.c, str(row["entry_id"]))} - {str(money["account_id"])}
    return rest == {account_id}


def transfer(ctx: Ctx, row: Any, money: Any, other: Any) -> None:
    """One entry for both sides: Dr the account money went to, Cr the one it left."""
    other_money = SK.get(ctx.c, "fin_money_accounts", str(other["money_account_id"]))
    here, there = gl_account(ctx, money), gl_account(ctx, other_money)
    amount = int(row["amount"])
    first = sorted([str(row["id"]), str(other["id"])])
    done = posting.post_entry(
        ctx.c,
        {
            "date": open_day(ctx, max(str(row["txn_date"]), str(other["txn_date"]))),
            "source": "bank",
            "source_id": fresh_source(ctx, "bank", f"transfer:{first[0]}:{first[1]}"),
            "memo": f"Transfer: {money['name']} / {other_money['name']}"[:200],
            "lines": [feed_line(here.id, amount), feed_line(there.id, -amount)],
        },
        at=ctx.at,
    )
    mark_posted(ctx, [str(row["id"]), str(other["id"])], str(done["entry_id"]))
    out_leg, in_leg = (row, other) if amount < 0 else (other, row)
    SK.settle_pair(ctx.c, str(out_leg["id"]), str(in_leg["id"]), ctx.at)  # a Finance transfer, if one fits


# ------------------------------------------------------------------------------------------------ categorize
def seen(ctx: Ctx, who: str, row: Any) -> bool:
    from .tab import sees_card, sees_money_account

    view = ctx.view(who)
    money = SK.get(ctx.c, "fin_money_accounts", str(row["money_account_id"]))
    if money is not None and sees_money_account(ctx, view, money):
        return True
    card = SK.get(ctx.c, "fin_cards", str(row["card_id"] or "")) if row["card_id"] else None
    return card is not None and sees_card(ctx, view, card, "")


def categorize_feed(ctx: Ctx, who: str, p: V.Payload) -> Plan:
    """Move a feed row to a line and tags (reverse and post again), or ignore it. A row a done reconciliation
    cleared, or one side of a transfer, stays as it is. A row that marked payments may be waiting for is not posted
    here either: that would be a second bank line beside the payments' own (feed_match links it). Ignoring posts
    nothing, so it is allowed."""
    V.only(p, ("feed_id", "account_id", "tags", "ignore"))
    row = SK.get(ctx.c, "fin_feed_txns", V.text(p, "feed_id", 80))
    if row is None or not seen(ctx, who, row):
        raise FinanceError(NOT_FOUND, "no such feed row in your view")
    if row["reconciliation_id"]:
        raise FinanceError(CONFLICT, "that row is reconciled; undo the reconciliation to change it")
    if str(row["status"]) == "covered" or covered_day(ctx, str(row["txn_date"])):
        raise FinanceError(
            CONFLICT,
            "that row is covered history: its month holds raw totals, so it is not posted "
            "here, and it still counts toward reconciliation",
        )
    if row["entry_id"] and len(SK.rows_of_entry(ctx.c, str(row["entry_id"]))) > 1:
        raise FinanceError(CONFLICT, "that row is a transfer between your own accounts")
    from .topups import is_top_up  # lazy: topups posts through this module's helpers

    if row["entry_id"] and is_top_up(SL.entry_row(ctx.c, str(row["entry_id"]))):
        raise FinanceError(CONFLICT, "that row is the bank side of an Agent Tools top-up; its entry is the top-up's")
    if SK.refunds_of(ctx.c, str(row["id"])):  # a refund reverses this row's lines where they were posted
        raise FinanceError(
            CONFLICT,
            "that row has a refund posted against it, which reverses its lines on the account "
            "they were posted to; it cannot be moved or ignored",
        )
    amount = int(row["amount"])
    money = SK.get(ctx.c, "fin_money_accounts", str(row["money_account_id"]))
    mirrored = ctx.book.mode == "mirror"
    if mirrored:
        from .mirror import check_feed

        check_feed(ctx, row, ignore=V.flag(p, "ignore"))
    if V.flag(p, "ignore"):

        def ignore(aid: str) -> Result:
            if mirrored:
                from .mirror import ignore_feed

                ignore_feed(ctx, row)
            else:
                before = opening_terms(ctx)
                undo(ctx, row)
                shift_openings(ctx, before)  # the books let go of the row with no bank movement: the opening takes it
            _set_aside_refund(ctx, row)
            return {"feed_id": str(row["id"]), "status": "ignored"}

        return Plan(
            K.default_gate(ctx.org, who, "categorize"),
            f"Ignore {_row_words(ctx, row)}",
            ignore,
            facts={"amount": abs(amount), "counterparty": str(row["counterparty"])},
        )
    if row["pending"]:
        raise FinanceError(CONFLICT, "that row is still pending at the bank")
    if money is not None and documents.may_wait(ctx, row, money):
        raise FinanceError(
            CONFLICT,
            "that row may be a payment already marked paid that waits for its bank row; link it with feed_match",
        )
    if documents.several_match(ctx, row):
        raise FinanceError(
            CONFLICT,
            "that row may pay one of several open documents for its amount; link it to the "
            "one it pays first (bill_mark_paid or invoice_record_payment with its feed_id)",
        )
    account = ctx.accounts.get(V.text(p, "account_id", 80))
    if account is None or not account.active:
        raise FinanceError(NOT_FOUND, "no such account")
    tags = shared.check_tags(ctx, posting.with_team(ctx, L.tags(p.get("tags"))))
    if not may_write(ctx, who, account.id, tags):
        raise denied("that line or those tags are outside your view")
    gl = gl_account(ctx, money)
    t = F.FeedTxn(
        provider_id=str(row["provider_id"]),
        account_id="",
        amount=amount,
        txn_date=str(row["txn_date"]),
        status=F.POSTED,
        kind=str(row["kind"]),
        counterparty=str(row["counterparty"]),
        description=str(row["description"]),
        card_id=str(row["card_id"] or ""),
    )

    def apply(aid: str) -> Result:
        _set_aside_refund(ctx, row)
        if mirrored:
            from .mirror import write_feed

            return write_feed(ctx, row, account, tags, gl, by=who, action_id=aid)
        left = left_of(ctx, row)  # only the part no payment has applied is posted here
        taken = provider_fee(row, money)  # a sale's fee is part of its gross, which a payment settles
        if left + taken == 0:
            raise FinanceError(CONFLICT, "that bank row is already applied in full")
        before = opening_terms(ctx)  # a row that was ignored comes back into the books with no bank movement
        if row["entry_id"]:
            unpost_row(ctx, row, "re-categorized")
        holds = [str(row["hold_id"])] if row["hold_id"] and amount < 0 else []
        fee = provider_fee_line(ctx, row, money)
        lines = [feed_line(account.id, -(left + taken), tags, t.counterparty)]
        if fee is not None:
            lines.append(fee)
        entry = post_row(ctx, str(row["id"]), replace(t, amount=left), lines, gl.id, holds)
        mark_posted(ctx, [str(row["id"])], entry)
        shift_openings(ctx, before)
        return {"feed_id": str(row["id"]), "entry_id": entry}

    return Plan(
        K.default_gate(ctx.org, who, "categorize"),
        f"Post {_row_words(ctx, row)} to {account.code} {account.name}",
        apply,
        facts={
            "amount": abs(amount),
            "counterparty": str(row["counterparty"]),
            "accounts": [account.code],
            **{f"tags.{k}": v for k, v in tags.items()},
        },
    )


ROW_WHO_MAX = 40  # who a bank row was with, as an OK names it


def _row_words(ctx: Ctx, row: Any) -> str:
    """A bank row as an OK names it, so a person tells one from the next: its amount, who it was with and its date
    ("the 6,000.00 USD bank row from Acme on 2026-11-20")."""
    amount = int(row["amount"])
    who = " ".join(str(row["counterparty"] or row["description"] or "").split())
    if len(who) > ROW_WHO_MAX:  # so the day and the account still fit an ask's first line
        who = who[: ROW_WHO_MAX - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "\u2026"
    with_whom = f" {'to' if amount < 0 else 'from'} {who}" if who else ""
    return f"the {abs(amount) / 100:,.2f} {ctx.book.base_currency} bank row{with_whom} on {row['txn_date']}"


def by_rule_again(ctx: Ctx, row: Any, money: Any) -> str:
    """Settle a past row again as a new row would be (_settle), when it still waits for a category: new with no entry,
    or posted to the automatic default (default_debit; for a card Tico issued, its budget line: default_card). It settles in a savepoint and is kept only when
    a posting rule posted it; anything else that takes it there (a payment, a document, a Stripe payout, a refund, a
    top-up, a canceled payment, an ask) is undone, so the row and its asks stay as they were. The default's entry is
    reversed first, as categorize does, and the row's unsent ask is withdrawn. A row in a closed period is not changed.
    Says "posted", "closed", "failed" (it raised: undone alone, the others go on) or "". The caller keeps the opening in
    step (shift_openings)."""
    fid = str(row["id"])
    if (
        row["request_id"]
        or row["refund_of"]
        or int(row["amount"]) == 0
        or str(row["provider_status"] or "") in (*F.VOID, F.REVERSED, "returned")
        or str(row["kind"]) in (*F.TRANSFER_KINDS, *F.BREX_CARD_PAYMENTS)
    ):
        return ""
    if str(money["kind"]) not in ("bank", "card_program") or ctx.book.mode == "mirror":
        return ""
    if covered_day(ctx, str(row["txn_date"])) or _awaiting_sign(ctx, money):
        return ""
    # A charge on a card Tico issued settles as one (posting_rules.card_lines: its use, hold and holder tag stay);
    # any other card row (a Mercury debit card, a card Tico did not issue) as a bank row does.
    card = SK.get(ctx.c, "fin_cards", str(row["card_id"])) if row["card_id"] else None
    issued = card is not None and str(money["kind"]) == "card_program"
    if row["entry_id"] and not (default_card(ctx, row, card) if issued else default_debit(ctx, row)):
        return ""
    rule = posting_rules.first_for(ctx, posting_rules.feed_facts(row, money))
    if rule is None or rule.then.outcome != "post" or not posting_rules.usable(ctx, rule.then):
        return ""
    if SL.closed_on(ctx.c, ctx.book.id, str(row["txn_date"])):
        return "closed"
    mark = _alone(ctx.c)
    try:
        if row["entry_id"]:
            unpost_row(ctx, row, "a posting rule took it")
        done = _settle(ctx, SK.get(ctx.c, "fin_feed_txns", fid), money, card, _txn_of(row))
    except Exception:
        _undo_alone(ctx.c, mark)
        log.exception("Finance: feed row %s did not settle again by the posting rules", fid)
        return "failed"
    if done != RULE:
        _undo_alone(ctx.c, mark)
        return ""
    ctx.c.execute(f"RELEASE SAVEPOINT {_ALONE}")
    SK.withdraw_asks(ctx.c, CATEGORY_EVENT, fid)
    return "posted"


_ALONE = "fin_row_alone"


def _alone(c: Any) -> int:
    """Open the savepoint one row's settling runs in; how many after-commit callbacks were queued before it."""
    c.execute(f"SAVEPOINT {_ALONE}")
    hooks = cast(list[object] | None, getattr(c, "after_commit", None))
    return len(hooks) if hooks is not None else 0


def _undo_alone(c: Any, mark: int) -> None:
    """Undo that row's settling, with the after-commit callbacks it queued."""
    c.execute(f"ROLLBACK TO SAVEPOINT {_ALONE}")
    c.execute(f"RELEASE SAVEPOINT {_ALONE}")
    hooks = cast(list[object] | None, getattr(c, "after_commit", None))
    if hooks is not None:
        del hooks[mark:]


def default_debit(ctx: Ctx, row: Any) -> bool:
    """Whether a posted row sits on the automatic Other expenses default _settle gives a debit nothing else took: its
    live entry is the Other expenses line alone, shared with no other row, with no refund posted against it and no
    document settled from it; the default's needs_category ask was raised for it (a payment, a contact default or a
    rule that posts to Other expenses on purpose raises none); and no categorize or split by hand put it there."""
    other = by_code(ctx, OTHER)
    fid = str(row["id"])
    return (
        other is not None
        and _only_line(ctx, row, other.id)
        and SK.asked(ctx.c, CATEGORY_EVENT, fid)
        and not SAP.categorized_into(ctx.c, str(row["entry_id"]))
        and not _split_by_hand(ctx, row)
        and not SK.refunds_of(ctx.c, fid)
        and not SAP.settled_from(ctx.c, "feed", fid)
    )


def _split_by_hand(ctx: Ctx, row: Any) -> bool:
    """Whether a person or a bot split a line of the row's entry between teammates (an attribution override): a re-post
    would drop it, as it would a categorize."""
    lines = [str(r["id"]) for r, _ in SL.entry_lines(ctx.c, str(row["entry_id"]))]
    return bool(ATT.lines_owned_by_people(ctx.c, lines))


def default_card(ctx: Ctx, row: Any, card: Any) -> bool:
    """Whether a posted charge on a card Tico issued sits on the card's default (card_line: its budget's line, else
    Other expenses) that _settle gives it when no posting rule matched: that line alone, shared with no other row, no
    refund posted against it, no document settled from it, and no categorize or split by hand put it there."""
    fid = str(row["id"])
    return (
        _only_line(ctx, row, card_line(ctx, card)[0])
        and not SAP.categorized_into(ctx.c, str(row["entry_id"]))
        and not _split_by_hand(ctx, row)
        and not SK.refunds_of(ctx.c, fid)
        and not SAP.settled_from(ctx.c, "feed", fid)
    )


def reversal_locked(ctx: Ctx, entry_id: str) -> bool:
    """Whether reversing this entry would unpost a row a done reconciliation cleared."""
    return any(r["reconciliation_id"] for r in SK.rows_of_entry(ctx.c, entry_id))


# ------------------------------------------------------------------------------------------------ reconcile
def _signed(money: Any, shown: int) -> int:
    """A statement balance as the books hold it: a card statement shows what is owed (positive), which is a credit
    balance on the liability, so it is negated; a bank statement shows the balance."""
    return -shown if str(money["kind"]) == "card_program" else shown


def _book_gap(ctx: Ctx, money: Any, end: str, cleared: set[str], statement: int) -> int:
    """How far the books are from the statement: the money account's whole GL balance through `end` (every entry on
    that line: feed postings, journals, an opening balance), with each uncleared row's own entries through `end`
    (an original a later correction reversed on an open day still counts there) swapped for what the statement holds
    of it: its live entry when it is being cleared, else nothing. 0 when the GL line is the statement. With no GL
    line, 0."""
    gl = str(money["account_id"] or "")
    if not gl:
        return 0
    balance = SK.balances(ctx.c, ctx.book.id, end, [gl]).get(gl, 0)
    for r in SK.row_effects(ctx.c, ctx.book.id, str(money["id"]), gl, end):
        balance -= int(r["through_amount"])
        if str(r["id"]) in cleared:
            balance += int(r["live_amount"])
    return statement - balance


def _raw_on_line(ctx: Ctx, money: Any, after: str | None = None, through: str | None = None) -> int:
    """What the live raw-totals entries put on this money account's GL line between `after` (exclusive) and `through`
    (inclusive), counted once against the lowest-id money account on that line (as opening_figure counts it)."""
    book, gl = ctx.book.id, str(money["account_id"] or "")
    if not gl or SK.money_on_line(ctx.c, book, gl) != str(money["id"]):
        return 0
    return SR.line_movement(ctx.c, book, gl, after=after, through=through)


def reconcile(ctx: Ctx, who: str, p: V.Payload) -> Plan:
    """Tie a money account to its statement: the statement's end day and balance (from Mercury's statement when it
    has one, else typed), the cleared rows (default: every settled row through the end day not yet cleared), the
    difference and a status. Done (difference 0) locks the cleared rows; open keeps them editable."""
    V.only(p, ("money_account_id", "statement_end", "statement_balance", "cleared", "opening_balance"))
    money = SK.get(ctx.c, "fin_money_accounts", V.text(p, "money_account_id", 80))
    from .tab import sees_money_account

    if money is None or not sees_money_account(ctx, ctx.view(who), money):
        raise FinanceError(NOT_FOUND, "no such money account")
    end = V.day(p, "statement_end")
    last = SK.last_reconciliation(ctx.c, str(money["id"]))
    if last is not None and str(last["statement_end"]) >= end:
        raise FinanceError(CONFLICT, f"this account is reconciled through {last['statement_end']}")
    stmt = SK.statement(ctx.c, str(money["id"]), end)
    shown = V.opt_amount(p, "statement_balance")
    if shown is None:
        if stmt is None:
            raise invalid("no statement from the bank ends that day: enter its balance")
        shown = int(stmt["ending_balance"])
    window = {str(r["id"]): r for r in SK.feed_window(ctx.c, str(money["id"]), end)}
    if "cleared" in p:
        ids = V.texts(p, "cleared", 5000)
        missing = [i for i in ids if i not in window]
        if missing:
            raise invalid(
                f"{counted(len(missing), 'row is not a settled row', 'rows are not settled rows')} of this account "
                f"through {end}, or already cleared"
            )
    else:
        ids = sorted(window)
    if last is None:
        # A first reconciliation opens at the account's set opening balance (spec §4.1: set once when its backfill
        # finishes, never recomputed from a later balance, so a row the feed drops shows as a difference), plus what the
        # raw totals put on its GL line. A covered row is already in that opening, so it adds nothing here.
        typed = V.opt_amount(p, "opening_balance")
        if typed is not None:
            opening = _signed(money, typed)
        else:
            opening = opening_amount(ctx, money, end) + _raw_on_line(ctx, money, through=end)
    else:
        if "opening_balance" in p:
            raise invalid("the opening balance is the last reconciliation's")
        # The raw totals posted since the last reconciliation's end are on the books at this end, so they move it too.
        opening = int(last["cleared_total"]) + _raw_on_line(ctx, money, after=str(last["statement_end"]), through=end)
    total = opening + sum(int(window[i]["amount"]) for i in ids if str(window[i]["status"]) != "covered")
    difference = _signed(money, shown) - total
    book_gap = _book_gap(ctx, money, end, set(ids), _signed(money, shown))
    waiting, waiting_total = SK.feed_outstanding(ctx.c, str(money["id"]), end)
    status = "done" if difference == 0 and book_gap == 0 else "open"

    def apply(aid: str) -> Result:
        rid = SK.insert(
            ctx.c,
            "fin_reconciliations",
            {
                "money_account_id": str(money["id"]),
                "statement_end": end,
                "statement_balance": shown,
                "cleared": SK.dump(ids),
                "difference": difference,
                "status": status,
                "completed_at": ctx.at if status == "done" else None,
                "cleared_total": total,
                "statement_id": str(stmt["id"]) if stmt is not None else None,
                "action_id": aid,
                "created_at": ctx.at,
                "created_by": who,
            },
        )
        if status == "done":
            SK.set_cleared(ctx.c, ids, rid, ctx.at)
        return {
            "reconciliation_id": rid,
            "status": status,
            "difference": difference,
            "cleared": len(ids),
            "book_difference": book_gap,
            "outstanding": waiting,
            "outstanding_total": waiting_total,
        }

    return Plan(K.default_gate(ctx.org, who, "reconcile"), f"Reconcile {money['name']} through {end}", apply)


def reconcile_undo(ctx: Ctx, who: str, p: V.Payload) -> Plan:
    """Undo the latest done reconciliation of an account: its rows are editable again."""
    V.only(p, ("reconciliation_id",))
    rec = SK.get(ctx.c, "fin_reconciliations", V.text(p, "reconciliation_id", 80))
    money = SK.get(ctx.c, "fin_money_accounts", str(rec["money_account_id"])) if rec is not None else None
    from .tab import sees_money_account

    if rec is None or money is None or not sees_money_account(ctx, ctx.view(who), money):
        raise FinanceError(NOT_FOUND, "no such reconciliation")
    last = SK.last_reconciliation(ctx.c, str(money["id"]))
    if last is None or str(last["id"]) != str(rec["id"]):
        raise FinanceError(CONFLICT, "only the latest done reconciliation of an account can be undone")

    def apply(aid: str) -> Result:
        ids = [str(r) for r in SK.loads_list(rec["cleared"])]
        SK.set_cleared(ctx.c, ids, None, ctx.at)
        SK.update(ctx.c, "fin_reconciliations", str(rec["id"]), {"undone_at": ctx.at, "undone_by": who})
        return {"reconciliation_id": str(rec["id"]), "undone": True}

    return Plan(
        K.default_gate(ctx.org, who, "reconcile_undo"),
        f"Undo the {rec['statement_end']} reconciliation of {money['name']}",
        apply,
    )


# ------------------------------------------------------------------------------------------------ a source's page
def _in_view(ctx: Ctx, who: str, money: Sequence[Any], lines: Sequence[L.Account] = ()) -> None:
    """Sources actions act on what the actor sees (finance.admin grants no view, §7.5): the sources view, every money
    account they touch (with its balance sheet line) and every line they map onto."""
    from .tab import sees_money_account

    if who == SYSTEM:
        return
    view = ctx.view(who)
    if not (view.everything or view.sources):
        raise denied("sources are the owner's unless granted")
    if not all(sees_money_account(ctx, view, m) for m in money) or not all(
        view.everything or view.sees_account(a) for a in lines
    ):
        raise FinanceError(NOT_FOUND, "no such money account")


def _connection(ctx: Ctx, who: str, p: V.Payload) -> Any:
    row = SK.get(ctx.c, "fin_connections", V.text(p, "connection_id", 80))
    if row is None:
        raise FinanceError(NOT_FOUND, "no such connection")
    _in_view(
        ctx, who, [m for m in SK.money_accounts(ctx.c, ctx.book.id) if str(m["connection_id"] or "") == str(row["id"])]
    )
    return row


def connection_sync(ctx: Ctx, who: str, p: V.Payload) -> Plan:
    """Sync now (the Sources page): the connection's next sync is due at once, and so is the poll of each payment from
    it waiting on the bank (a rejection in Mercury lands now, not on the poll cadence); the worker is woken after
    commit."""
    V.only(p, ("connection_id",))
    row = _connection(ctx, who, p)
    if str(row["status"]) == "disconnected":
        raise FinanceError(CONFLICT, "that connection is disconnected; connect it again")

    def apply(aid: str) -> Result:
        SK.update(ctx.c, "fin_connections", str(row["id"]), {"next_sync_at": ctx.at, "updated_at": ctx.at})
        SK.payments_poll_now(ctx.c, str(row["id"]), ctx.at)
        return {"connection_id": str(row["id"]), "next_sync_at": ctx.at}

    return Plan(K.ALLOW, f"Sync {row['name']} now", apply)


def connection_disconnect(ctx: Ctx, who: str, p: V.Payload) -> Plan:
    """Stop syncing a connection. Its money accounts, feed and entries stay in the books (connecting the same Mercury
    accounts again picks them up). Refused while a payment from it is in flight or a call to it is still owed, since
    only the connection can finish those. The token stays in Tico's credentials until someone deletes it there."""
    V.only(p, ("connection_id",))
    row = _connection(ctx, who, p)
    if str(row["status"]) == "disconnected":
        raise FinanceError(CONFLICT, "that connection is already disconnected")
    paying, calls = SK.connection_busy(ctx.c, str(row["id"]))
    if paying or calls:
        raise FinanceError(
            CONFLICT,
            f"{counted(paying, 'payment')} and {counted(calls, 'card or recipient call')} are still in flight "
            "on this connection; let them finish or cancel them first",
        )

    def apply(aid: str) -> Result:
        SK.update(
            ctx.c,
            "fin_connections",
            str(row["id"]),
            {"status": "disconnected", "next_sync_at": None, "updated_at": ctx.at},
        )
        for m in SK.money_accounts(ctx.c, ctx.book.id):
            if str(m["connection_id"] or "") == str(row["id"]):
                SK.update(ctx.c, "fin_money_accounts", str(m["id"]), {"status": "disconnected", "updated_at": ctx.at})
        return {"connection_id": str(row["id"]), "status": "disconnected"}

    return Plan(K.ALLOW, f"Disconnect {row['name']}", apply)


def connection_map(ctx: Ctx, who: str, p: V.Payload) -> Plan:
    """Map a money account to another line of the books (a bank to an asset, a card program to a liability), one
    money account per line. Postings from now on use the new line; entries already posted stay where they are (move
    them with a journal entry), so a later reconciliation shows any difference until they are moved."""
    V.only(p, ("money_account_id", "account_id"))
    money = SK.get(ctx.c, "fin_money_accounts", V.text(p, "money_account_id", 80))
    if money is None or str(money["book_id"]) != ctx.book.id:
        raise FinanceError(NOT_FOUND, "no such money account")
    gl = ctx.accounts.get(V.text(p, "account_id", 80))
    if gl is None or not gl.active:
        raise FinanceError(NOT_FOUND, "no such account")
    _in_view(ctx, who, [money], [gl])
    want = "liability" if str(money["kind"]) == "card_program" else "asset"
    if gl.type != want:
        raise invalid(f"a {'card program' if want == 'liability' else 'bank account'} maps to an {want} line")
    if any(
        str(m["account_id"] or "") == gl.id and str(m["id"]) != str(money["id"])
        for m in SK.money_accounts(ctx.c, ctx.book.id)
    ):
        raise FinanceError(CONFLICT, f"{gl.name} already belongs to another money account")
    old = ctx.accounts.get(str(money["account_id"] or ""))
    posted = SK.money_posted(ctx.c, str(money["id"]))

    def apply(aid: str) -> Result:
        SK.update(ctx.c, "fin_money_accounts", str(money["id"]), {"account_id": gl.id, "updated_at": ctx.at})
        return {
            "money_account_id": str(money["id"]),
            "account_id": gl.id,
            "code": gl.code,
            "previous_account_id": old.id if old else None,
            "posted_before": posted,
        }

    return Plan(
        K.ALLOW,
        f"Map {money['name']} to {gl.code} {gl.name}"
        + (
            f" ({counted(posted, 'posted row stays', 'posted rows stay')} on {old.code} {old.name})"
            if posted and old
            else ""
        ),
        apply,
    )


def money_account_add(ctx: Ctx, who: str, p: V.Payload) -> Plan:
    """Add a bank account or card Tico cannot connect: a money account with no provider and no connection, whose rows
    come from statement uploads (statement_upload.py) and which reconciles like any other. It maps to `account_id` when
    given (an asset line for a bank or debit card, a liability line for a credit card, one money account per line), else
    to a new line made as connecting makes one (from 1000 for cash, 2100 for a credit card). A mirrored book refuses it
    (mirror.REFUSED): its accounts are the provider's."""
    V.only(p, ("kind", "name", "last4", "subtype", "account_id"))
    kind = V.choice(p, "kind", ("bank", "card_program"))
    name = V.text(p, "name", 120)
    last4 = V.opt_text(p, "last4", 4) or None
    if last4 is not None and not (len(last4) == 4 and last4.isdigit()):
        raise invalid("last4 is the account number's last 4 digits")
    subtypes = ("checking", "savings") if kind == "bank" else ("credit", "debit")
    subtype = V.choice(p, "subtype", subtypes, subtypes[0])
    credit = kind == "card_program" and subtype == "credit"
    want = "liability" if credit else "asset"
    gl: L.Account | None = None
    if p.get("account_id") is not None:
        gl = ctx.accounts.get(V.text(p, "account_id", 80))
        if gl is None or not gl.active:
            raise FinanceError(NOT_FOUND, "no such account")
        if gl.type != want:
            raise invalid(f"a {'credit card' if credit else 'bank account'} maps to an {want} line")
        if any(str(m["account_id"] or "") == gl.id for m in SK.money_accounts(ctx.c, ctx.book.id)):
            raise FinanceError(CONFLICT, f"{gl.name} already belongs to another money account")
    _in_view(ctx, who, [], [gl] if gl is not None else [])
    labeled = f"{name} ••{last4}" if last4 else name

    def apply(aid: str) -> Result:
        line = gl or new_account(
            ctx, CARDS if credit else BANK, labeled, want, "credit_card" if credit else "bank", who
        )
        mid = SK.insert(
            ctx.c,
            "fin_money_accounts",
            {
                "book_id": ctx.book.id,
                "kind": kind,
                "subtype": subtype,
                "name": name,
                "provider": "",
                "connection_id": None,
                "account_id": line.id,
                "last4": last4,
                "holds_cash": 0 if credit else 1,
                "balance_currency": ctx.book.base_currency,
                "created_at": ctx.at,
                "created_by": who,
            },
        )
        return {"money_account_id": mid, "kind": kind, "account_id": line.id, "code": line.code}

    return Plan(K.ALLOW, f"Add {labeled} ({'card' if kind == 'card_program' else 'bank'}, no connection)", apply)


# A Stripe connection's own lines (stripe_post): the setting, and the type of line it may name.
STRIPE_LINE_SETTINGS = {"transfer_account_id": "expense", "capital_account_id": "liability"}


def stripe_lines(ctx: Ctx, p: V.Payload, provider: str) -> dict[str, str]:
    """The Stripe line settings `p` gives (STRIPE_LINE_SETTINGS), each an active line of its type, or "" to clear it."""
    out: dict[str, str] = {}
    for key, type_ in STRIPE_LINE_SETTINGS.items():
        if key not in p:
            continue
        if provider != "stripe":
            raise invalid(f"{key} is a Stripe connection's setting")
        line = V.opt_text(p, key, 120) or ""
        found = ctx.accounts.get(line)
        if line and (found is None or not found.active or found.type != type_):
            raise invalid(f"{key} is an active {type_} line in the books")
        out[key] = line
    return out


def connection_settings(ctx: Ctx, who: str, p: V.Payload) -> Plan:
    """Set the Mercury user a card is issued to when the card names none (`card_user_id`): one of the connection's own
    users, or empty to clear it. A card never falls back to a guessed user (cards.py `_mercury_user`). On a Stripe
    connection, the lines its Connect transfers (`transfer_account_id`, an expense) and its Stripe Capital loan
    (`capital_account_id`, a liability) post to, or empty to clear one (stripe_post then finds or makes the line). A
    setting left out is unchanged."""
    V.only(p, ("connection_id", "card_user_id", *STRIPE_LINE_SETTINGS))
    row = _connection(ctx, who, p)
    if str(row["status"]) == "disconnected":
        raise FinanceError(CONFLICT, "that connection is disconnected")
    changes: dict[str, str] = {}
    if "card_user_id" in p:
        user = V.opt_text(p, "card_user_id", 120) or ""
        if user and user not in {str(u["provider_user_id"]) for u in SK.provider_users_on(ctx.c, str(row["id"]))}:
            raise invalid("that is not a Mercury user on this connection")
        changes["card_user_id"] = user
    changes.update(stripe_lines(ctx, p, str(row["provider"])))

    def apply(aid: str) -> Result:
        settings = {k: v for k, v in SK.loads(row["settings"]).items() if k not in changes}
        settings.update({k: v for k, v in changes.items() if v})
        SK.update(ctx.c, "fin_connections", str(row["id"]), {"settings": SK.dump(settings), "updated_at": ctx.at})
        return {"connection_id": str(row["id"]), **{k: v or None for k, v in changes.items()}}

    user = changes.get("card_user_id")
    if user is None:
        what = f"Change the Stripe lines on {row['name']}"
    else:
        what = f"Issue cards on {row['name']} to {user}" if user else f"Clear the card user on {row['name']}"
    return Plan(K.ALLOW, what, apply)


__all__ = [
    "connection_create",
    "connection_sync",
    "connection_disconnect",
    "connection_map",
    "connection_settings",
    "money_account_add",
    "ingest",
    "categorize_feed",
    "reconcile",
    "reconcile_undo",
    "set_balance",
    "event",
    "card_line",
    "undo",
    "reversal_locked",
    "new_account",
    "MATCH_DAYS",
    "card_used",
]
