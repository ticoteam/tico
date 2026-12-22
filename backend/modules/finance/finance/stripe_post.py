"""Stripe balance activity in the books (spec §9). The Stripe balance is one money account, and each balance transaction
posts by its own day. A sale is the open invoice it pays when the contact's name matches: one settles it, an invoice
already paid takes a customer credit and a person is asked, and several candidates post nothing and ask. A sale that
matches no invoice takes its posting rule's account, tags and contact (income when no rule covers it) and posts with the
day's summary entry, linked to its row; a rule that asks holds the sale for a person. A row that arrives for a day
already summarized adds an adjusting entry. A refund, dispute or returned refund reverses or restores its sale's own
lines in proportion, and gives back its share of any invoice the sale paid. A payout posts on its day to payouts in
transit and clears when the bank deposit of the same amount arrives: a deposit that looks like Stripe's, and no other
receipt. A platform's other balance activity (Connect transfers, Stripe Capital, reserves, platform fees; see F.STRIPE_CONNECT
and the kinds after it) posts its gross to its own line with the day's summary, as an ordinary sale does, a posting rule
overriding it. A kind Finance does not map posts to Stripe suspense, so the balance still ties, and is asked about once
per Stripe account and kind (_ask_kind), never row by row; a posting rule that covers it takes the rows after it. Called
from banking's settle step and from the sync worker, inside the caller's transaction."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any, cast

from . import banking, documents, posting, posting_rules
from .context import Ctx
from .core import ap as AP
from .core import dates
from .core import feeds as F
from .core import ledger as L
from .core.errors import invalid
from .core.org import SYSTEM
from .store import ap as SAP
from .store import banking as SK
from .store import budgets as SB
from .store import ledger as SL

INCOME_CODE = "4000"
FEES_CODE, FEES_NAME = "6200", "Payment processing fees"
TRANSIT_CODE, TRANSIT_NAME = "1060", "Stripe payouts in transit"
# The lines a platform's other balance activity posts to, found by name (any case) or made at the first free code from
# the one given: (setting naming the line on the connection, or "", base code, name, type, subtype of the parent line).
Line = tuple[str, str, str, str, str]
CONNECT_LINE: Line = ("transfer_account_id", "5300", "Payouts to connected accounts", "expense", "cogs")
CAPITAL_LINE: Line = ("capital_account_id", "2500", "Stripe Capital loan", "liability", "")
RESERVE_LINE: Line = ("", "1070", "Stripe reserve", "asset", "")
SUSPENSE_LINE: Line = ("", "1080", "Stripe suspense", "asset", "")
STALE_DAYS = 7  # an item still waiting after this many days is asked about
SUMMARY = "summary"  # the raw copy's mark: the row posts in its day's summary entry
COUNTER = "counter"  # a summarized sale's own counter lines: [account, amount, tags, contact] each
GAVE = "gave"  # a refund's shares: settlement id -> what it gave that settlement (negative: took back)
SUMMARY_ENTRY = (
    "summary_entry"  # a row that left its summary: the summary entry it was in (reversed; its period holds it)
)
WAITING = (*F.STRIPE_UNWINDS, *F.STRIPE_PAYOUT_BACK)  # rows that wait for the sale or payout they are about
WAITING_MOST = 200
FAR_PAST = "0000-01-01"

Share = tuple[str, int, dict[str, str], str]  # (account id, amount, tags, contact id) of one line to post


def settle(ctx: Ctx, row: Any, money: Any, t: F.FeedTxn) -> None:
    """Post one Stripe balance transaction the first time it is seen: a row never changes after. What needs another row
    waits as new (see batch_done); any other kind posts with the day's summary (_other)."""
    if row["entry_id"]:
        return
    fid = str(row["id"])
    gross, fee = F.stripe_parts(t.raw)
    if t.kind == F.STRIPE_PAYOUT:
        _payout(ctx, row, money, t)
        return
    if t.kind in F.STRIPE_PAYOUT_BACK:
        _payout_back(ctx, row, money, t)
        return
    if gross == 0 and fee == 0:
        SK.update(ctx.c, "fin_feed_txns", fid, {"status": "ignored", "updated_at": ctx.at})
    elif t.kind in F.STRIPE_CHARGES:
        _sale(ctx, row, money, t, gross, fee)
    elif t.kind in F.STRIPE_UNWINDS:
        _unwind(ctx, row, money, t, gross, fee)
    elif t.kind in F.STRIPE_COSTS:
        _to_summary(ctx, row)
    else:
        _other(ctx, row, money, t, gross)


def bank_deposit(ctx: Ctx, row: Any, money: Any, t: F.FeedTxn) -> bool:
    """A bank deposit that looks like a Stripe payout clears the one payout of its amount in transit, once. True when it
    is one (it waits as new until its payout is there, or a person picks between several). False leaves any other
    receipt to the posting rules."""
    if str(money["kind"]) != "bank" or t.amount <= 0 or "STRIPE" not in f"{t.counterparty} {t.description}".upper():
        return False
    start, end = _window(t.txn_date)
    found = SK.stripe_transit(ctx.c, ctx.book.id, start=start, end=end, amount=-t.amount, most=WAITING_MOST)
    if len(found) > 1:
        _ask(ctx, str(row["id"]), "several Stripe payouts could be this deposit", "ambiguous")
    elif found:
        _clear(ctx, found[0], row, money)
    return True


def batch_done(ctx: Ctx, money: Any) -> None:
    """At the end of a batch: the waiting rows it may have completed post first, then the rows of kinds mapped since
    they were asked about (resettle), then the day's summary rows."""
    for row in SK.stripe_waiting(ctx.c, str(money["id"]), WAITING, WAITING_MOST):
        settle(ctx, row, money, _txn(row))
    resettle(ctx, money)
    _summarize(ctx, money)


MAPPED = (
    *F.STRIPE_CONNECT,
    *F.STRIPE_CAPITAL,
    *F.STRIPE_RESERVE,
    *F.STRIPE_PLATFORM_FEES,
    *F.STRIPE_OTHER_COSTS,
    *F.STRIPE_COSTS,
)  # the kinds an earlier Finance asked a person about row by row, and that post on their own now


def resettle(ctx: Ctx, money: Any) -> None:
    """Rows an earlier Finance left new and asked about one by one, of a kind that is mapped now (MAPPED): each settles
    again, and its per-row ask is withdrawn once it is on its way into the books (not yet sent on to Tico's rules; one
    already sent stays in the history, and the row leaves the review list as it posts). A row a posting rule still asks
    about stays as it is. Repeating it changes nothing: a settled row is no longer new."""
    for row in SK.stripe_unsettled(ctx.c, str(money["id"]), MAPPED, WAITING_MOST):
        settle(ctx, row, money, _txn(row))
        fresh = SK.get(ctx.c, "fin_feed_txns", str(row["id"]))
        if fresh is not None and (fresh["entry_id"] or SK.loads(fresh["raw"]).get(SUMMARY)):
            SK.withdraw_asks(ctx.c, banking.CATEGORY_EVENT, str(row["id"]))


@dataclass(frozen=True)
class Overdue:
    """What `overdue` found for `stale` to do: feed rows by id, the payouts and deposits with their day, and the rows
    waiting for their sale or payout by Stripe money account (an account with none may still have a summary to post)."""

    payouts: list[tuple[str, str]]
    deposits: list[tuple[str, str]]
    waiting: dict[str, list[str]]

    def __bool__(self) -> bool:
        return bool(self.payouts or self.deposits or self.waiting)


def overdue(ctx: Ctx) -> Overdue:
    """What waited past STALE_DAYS and still wants an ask or an entry: the search `stale` acts on, over every unposted row
    and payout. It writes nothing, so a sync runs it before its write transaction and no other writer waits for it. An
    item already asked about, or a refund whose sale is held, is left out: most passes find nothing."""
    cutoff = _cutoff(ctx)

    def unasked(rows: Sequence[Any]) -> list[tuple[str, str]]:
        return [(str(r["txn_date"]), str(r["id"])) for r in rows if not _asked_stale(ctx, str(r["id"]))]

    book, waiting = ctx.book.id, dict[str, list[str]]()
    for m in SK.money_accounts(ctx.c, book):
        cut = _cut_history(ctx, m)
        if cut is None:
            continue
        mid = str(m["id"])
        ids = [
            str(r["id"])
            for r in SK.stripe_waiting(ctx.c, mid, WAITING, WAITING_MOST)
            if str(r["txn_date"]) <= cutoff
            and not (_sale_held(ctx, mid, _txn(r)) if cut else _asked_stale(ctx, str(r["id"])))
        ]
        if ids or (cut and SK.stripe_summary_rows(ctx.c, mid)):
            waiting[mid] = ids
    return Overdue(
        unasked(SK.stripe_transit(ctx.c, book, start=FAR_PAST, end=cutoff, amount=None, most=WAITING_MOST)),
        unasked(SK.stripe_deposits(ctx.c, book, start=FAR_PAST, end=cutoff, amount=None, most=WAITING_MOST)),
        waiting,
    )


def stale(ctx: Ctx, found: Overdue) -> None:
    """Asks about Stripe items that waited past STALE_DAYS: a payout with no deposit, a Stripe-looking deposit with no
    payout, and a refund, dispute or returned payout with nothing to reverse. Each is asked once. While a connection's
    backfill runs, a refund waiting for its older sale is expected and not asked about. Once a backfill that started at
    `history_from` has ended, a row whose sale or payout was never taken in is about one before that day: a refund,
    dispute or restore posts against Revenue (its sale is in the opening balance), and a returned payout to Stripe
    suspense, asked about once per kind. One whose sale is here but held waits for it. `found` was read before this
    transaction (overdue), so each item is checked again here: one that posted, cleared or changed since is left alone,
    and one that came since is the next pass's."""
    for fid in _still(ctx, SK.stripe_transit, found.payouts):
        _ask(ctx, fid, "its payout has no bank deposit", "stale")
    for fid in _still(ctx, SK.stripe_deposits, found.deposits):
        _ask(ctx, fid, "a Stripe deposit has no payout", "stale")
    cutoff = _cutoff(ctx)
    for m in SK.money_accounts(ctx.c, ctx.book.id) if found.waiting else ():
        mid = str(m["id"])
        cut = _cut_history(ctx, m)
        if mid not in found.waiting or cut is None:
            continue
        for fid in found.waiting[mid]:
            r = SK.get(ctx.c, "fin_feed_txns", fid)
            if r is None or str(r["status"]) != "new" or r["entry_id"] or str(r["kind"]) not in WAITING:
                continue
            if str(r["money_account_id"]) != mid or str(r["txn_date"]) > cutoff:
                continue
            if not cut:
                _ask(ctx, fid, "it has no sale or payout to post against", "stale")
                continue
            t = _txn(r)
            gross, _ = F.stripe_parts(t.raw)
            if _sale_held(ctx, mid, t):
                continue
            if t.kind in F.STRIPE_UNWINDS:
                _ordinary(ctx, r, m, t, gross, _income(ctx))
            else:
                _ordinary(ctx, r, m, t, gross, _line(ctx, m, SUSPENSE_LINE), unmapped=True)
        if cut:
            _summarize(ctx, m)


def _cutoff(ctx: Ctx) -> str:
    return (dates.day(ctx.today) - timedelta(days=STALE_DAYS)).isoformat()


def _asked_stale(ctx: Ctx, fid: str) -> bool:
    return SB.event_sent(ctx.c, banking.CATEGORY_EVENT, fid, "stale")


def _cut_history(ctx: Ctx, money: Any) -> bool | None:
    """Whether this Stripe money account's history starts at a `history_from`; None for another kind of account, and
    while its connection's backfill still runs."""
    if str(money["kind"]) != "stripe":
        return None
    conn = SK.get(ctx.c, "fin_connections", str(money["connection_id"] or "")) if money["connection_id"] else None
    conf = SK.loads(conn["settings"]) if conn is not None else {}
    if conn is not None and not conf.get("backfilled"):
        return None
    return bool(conf.get("history_from"))


def _sale_held(ctx: Ctx, money_id: str, t: F.FeedTxn) -> bool:
    """Whether a refund's or dispute's sale is here but held (asked, or waiting for its invoice): it waits for it."""
    link = str(t.raw.get("link") or "")
    if t.kind not in F.STRIPE_UNWINDS or not link:
        return False
    return SK.stripe_source(ctx.c, money_id, F.STRIPE_CHARGES, link) is not None


def _still(ctx: Ctx, find: Callable[..., list[Any]], found: Sequence[tuple[str, str]]) -> list[str]:
    """The (day, id) rows of `found` that `find` (stripe_transit or stripe_deposits) still answers, in order. It reads
    only their days, each once and whole."""
    live: dict[str, set[str]] = {}
    for day, _ in found:
        if day not in live:
            rows = find(ctx.c, ctx.book.id, start=day, end=day, amount=None, most=-1)
            live[day] = {str(r["id"]) for r in rows}
    return [fid for day, fid in found if fid in live[day]]


def fee_of(row: Any) -> int:
    """What a Stripe sale's fee took out of its net, in cents; 0 for any other row (a refund, a payout, a cost)."""
    if str(row["kind"]) not in F.STRIPE_CHARGES:
        return 0
    return F.stripe_parts(SK.loads(row["raw"]))[1]


def fee_line(ctx: Ctx, row: Any) -> dict[str, object] | None:
    """The line a Stripe sale's fee posts to fees, or None when it took no fee. What the sale settles is its gross, so
    the line it settles grosses up by this same fee."""
    fee = fee_of(row)
    return banking.feed_line(_fees(ctx).id, fee) if fee else None


# ------------------------------------------------------------------------------------------------ sales
def _sale(ctx: Ctx, row: Any, money: Any, t: F.FeedTxn, gross: int, fee: int) -> None:
    """A sale the way a bank receipt is matched: a payment marked from this account first (the sale's fee posts with
    it), then the one open invoice of its gross amount from a contact the billing name matches, then the customer's
    credit when that invoice is paid already. Anything unclear asks and posts nothing; a sale that matches none is
    ordinary (see _ordinary)."""
    fid = str(row["id"])
    if gross <= 0:
        _to_summary(ctx, row, [(_income(ctx).id, -gross, {}, "")])
        return
    fees = [banking.feed_line(_fees(ctx).id, fee)] if fee else []
    match = documents.expected_match(ctx, row, money, replace(t, amount=gross), posted=t, fees=fees)
    if match == documents.ASK:
        _ask(ctx, fid, "several marked payments could be this sale", "ambiguous")
        return
    if match:
        return
    owing = SAP.open_owing(ctx.c, "invoice", ctx.book.id, gross, documents.OWING_MOST + 1)
    if len(owing) > documents.OWING_MOST:
        _ask(ctx, fid, "too many open invoices owe this amount to tell apart", "ambiguous")
        return
    named = documents.named(t.counterparty, owing)
    if len(named) == 1:
        _settle_invoice(ctx, row, money, t, gross, fee, named[0])
        return
    if named or len(owing) > 1:
        _ask(ctx, fid, "several open invoices could be this sale", "ambiguous")
        return
    paid = SAP.paid_owing(ctx.c, "invoice", ctx.book.id, gross, documents.OWING_MOST + 1)
    named_paid = documents.named(t.counterparty, paid)
    if len(paid) > documents.OWING_MOST or len(named_paid) > 1 or (not named_paid and len(paid) > 1):
        _ask(ctx, fid, "several invoices this amount are paid or could be this sale", "ambiguous")
        return
    if named_paid:
        _credit(ctx, row, money, t, gross, fee, named_paid[0])
        return
    _ordinary(ctx, row, money, t, gross)


def _ordinary(
    ctx: Ctx, row: Any, money: Any, t: F.FeedTxn, gross: int, default: L.Account | None = None, unmapped: bool = False
) -> None:
    """A sale no invoice takes, or other balance activity (_other): the first posting rule that covers it says where its
    gross goes (an account, its tags and a contact, as on a bank row), and it posts with the day's summary. A rule that
    asks holds it for a person; with no rule it goes to `default` (income when none is given), and an `unmapped` kind is
    asked about once (_ask_kind)."""
    fid = str(row["id"])
    facts = {"amount": gross, "counterparty": t.counterparty, "description": t.description, "kind": t.kind}
    rule = AP.first_match(_rules(ctx), posting_rules.feed_facts(facts, money))
    if rule is None:
        if unmapped:
            _ask_kind(ctx, row, money, t.kind)
        counter: list[Share] = [((default or _income(ctx)).id, -gross, {}, "")]
    elif rule.then.outcome == "post" and posting_rules.usable(ctx, rule.then):
        counter = [
            (
                str(line["account_id"]),
                cast(int, line["amount"]),
                cast(dict[str, str], line["tags"]),
                str(line.get("contact_id") or ""),
            )
            for line in posting_rules.lines_for(ctx, facts, rule)
        ]
    else:
        _ask(ctx, fid, "a posting rule asks a person about this row")
        return
    _to_summary(ctx, row, counter)


def _rules(ctx: Ctx) -> list[AP.PostingRule]:
    """The posting rules, read once per Ctx: a batch settles many rows, and none of them writes a rule."""
    rules: list[AP.PostingRule] | None = ctx.memo.get("stripe:rules")
    if rules is None:
        rules = ctx.memo["stripe:rules"] = posting_rules.rules(ctx)
    return rules


def _other(ctx: Ctx, row: Any, money: Any, t: F.FeedTxn, gross: int) -> None:
    """Balance activity that is neither a sale, a refund, a payout nor Stripe's own fee: its gross to its kind's line
    (Connect transfers, Stripe Capital, reserves, platform fees, other costs), else to Stripe suspense, asked about once
    per kind. A posting rule overrides either, as it does a sale's."""
    if t.kind in F.STRIPE_CONNECT:
        line = _line(ctx, money, CONNECT_LINE)
    elif t.kind in F.STRIPE_CAPITAL:
        line = _line(ctx, money, CAPITAL_LINE)
    elif t.kind in F.STRIPE_RESERVE:
        line = _line(ctx, money, RESERVE_LINE)
    elif t.kind in F.STRIPE_PLATFORM_FEES:
        line = _income(ctx)
    elif t.kind in F.STRIPE_OTHER_COSTS:
        line = banking.by_code(ctx, banking.OTHER) or banking.new_account(
            ctx, banking.OTHER, "Other expenses", "expense", "other", SYSTEM
        )
    else:
        _ordinary(ctx, row, money, t, gross, _line(ctx, money, SUSPENSE_LINE), unmapped=True)
        return
    _ordinary(ctx, row, money, t, gross, line)


def _settle_invoice(ctx: Ctx, row: Any, money: Any, t: F.FeedTxn, gross: int, fee: int, doc: Any) -> None:
    """The sale pays the invoice: the receivable settles on the gross, the fee posts as an expense."""
    entry = _post_sale(ctx, row, money, t, gross, fee, documents.control(ctx, "invoice").id, doc)
    documents.settle(
        ctx,
        "invoice",
        str(doc["id"]),
        amount=gross,
        day=str(row["txn_date"]),
        from_kind="feed",
        from_id=str(row["id"]),
        entry_id=entry,
    )


def _credit(ctx: Ctx, row: Any, money: Any, t: F.FeedTxn, gross: int, fee: int, doc: Any) -> None:
    """The invoice it names is paid already: the money is a customer credit on the receivable, never income again, and
    a person decides what it is."""
    _post_sale(ctx, row, money, t, gross, fee, documents.control(ctx, "invoice").id, doc)
    _ask(ctx, str(row["id"]), "the invoice it names is paid already: the money is a customer credit", "paid")


def _post_sale(ctx: Ctx, row: Any, money: Any, t: F.FeedTxn, gross: int, fee: int, account_id: str, doc: Any) -> str:
    """One entry for a sale against a document: the document's account for the gross, the fee, and the balance's net."""
    contact = str(doc[f"{documents.CONTACT_OF['invoice']}_id"])
    lines = [banking.feed_line(account_id, -gross, {}, contact)]
    if fee:
        lines.append(banking.feed_line(_fees(ctx).id, fee))
    entry = banking.post_row(ctx, str(row["id"]), t, lines, _gl_of(ctx, money).id, [])
    banking.mark_posted(ctx, [str(row["id"])], entry)
    return entry


def _to_summary(ctx: Ctx, row: Any, counter: Sequence[Share] | None = None) -> None:
    """Marks the row for its day's summary entry (see _summarize_day), which posts it with the day's other ordinary rows.
    A sale carries the counter lines it posts to; a Stripe charge of its own (a cost) carries none."""
    raw = {**SK.loads(row["raw"]), SUMMARY: True}
    if counter is not None:
        raw[COUNTER] = [[account, amount, dict(tags), contact] for account, amount, tags, contact in counter]
    SK.update(ctx.c, "fin_feed_txns", str(row["id"]), {"raw": SK.dump(raw), "updated_at": ctx.at})


def _summarize(ctx: Ctx, money: Any) -> None:
    days: dict[str, list[Any]] = {}
    for r in SK.stripe_summary_rows(ctx.c, str(money["id"])):
        days.setdefault(str(r["txn_date"]), []).append(r)
    for day in sorted(days):
        _summarize_day(ctx, money, day, days[day])


def _summarize_day(ctx: Ctx, money: Any, day: str, rows: list[Any]) -> None:
    """A day's ordinary sales and Stripe charges, as summary entries: each sale's counter lines are summed per account,
    tags and contact; the fees and Stripe's own charges are expenses, and the balance takes the nets. A day whose lines
    would pass the journal cap posts as several journals, each balanced."""
    for chunk in _journals(ctx, rows):
        _post_summary(ctx, money, day, chunk)


def _journals(ctx: Ctx, rows: list[Any]) -> list[list[Any]]:
    """The day's rows in consecutive journals that each stay under the line cap: a line per account, tags and contact,
    plus one for the fees and one for the balance."""
    out: list[list[Any]] = []
    current: list[Any] = []
    keys: set[SummaryKey] = set()
    for r in rows:
        grown = keys | _row_keys(ctx, r)
        if current and len(grown) + 2 > L.MAX_LINES:
            out.append(current)
            current, grown = [], _row_keys(ctx, r)
        current.append(r)
        keys = grown
    if current:
        out.append(current)
    return out


SummaryKey = tuple[str, tuple[tuple[str, str], ...], str]  # (account id, tags, contact id) of one summary line


def _countered(r: Any, raw: Mapping[str, Any]) -> bool:
    """Whether a summarized row posts counter lines (a sale, or other activity with its line) rather than to fees (a
    Stripe cost)."""
    return str(r["kind"]) in F.STRIPE_CHARGES or COUNTER in raw


def _row_keys(ctx: Ctx, r: Any) -> set[SummaryKey]:
    """The summary lines a row adds: none for a cost, its counter lines otherwise."""
    raw = SK.loads(r["raw"])
    if not _countered(r, raw):
        return set()
    return {(account, tuple(sorted(tags.items())), contact) for account, _, tags, contact in _carried(ctx, raw)}


def _post_summary(ctx: Ctx, money: Any, day: str, rows: list[Any]) -> None:
    """One balanced journal for these rows of a day. The first journal of a day takes the day's id; a later batch's rows
    add an adjusting entry for their own rows only."""
    counter: dict[SummaryKey, int] = {}
    fees = net = 0
    for r in rows:
        raw = SK.loads(r["raw"])
        gross, fee = F.stripe_parts(raw)
        net += int(r["amount"])
        fees += fee
        if _countered(r, raw):
            for account, amount, tags, contact in _carried(ctx, raw):
                key = (account, tuple(sorted(tags.items())), contact)
                counter[key] = counter.get(key, 0) + amount
        else:
            fees -= gross
    lines: list[dict[str, object]] = [
        banking.feed_line(account, amount, dict(tags), contact)
        for (account, tags, contact), amount in sorted(counter.items())
        if amount
    ]
    if fees:
        lines.append(banking.feed_line(_fees(ctx).id, fees))
    roles: dict[int, str] = {}
    if net:
        roles[len(lines)] = L.MONEY_ROLE
        lines.append(banking.feed_line(_gl_of(ctx, money).id, net))
    if not lines:
        # The rows cancel out to the cent (a transfer and its full reversal): nothing to post. They are done with no
        # entry, as a zero row is, so the day never waits on an entry that cannot balance.
        for r in rows:
            SK.update(ctx.c, "fin_feed_txns", str(r["id"]), {"status": "ignored", "updated_at": ctx.at})
        return
    base = f"stripe:summary:{money['id']}:{day}"
    if SL.entry_by_source(ctx.c, ctx.book.id, "sync", base) is None:
        source_id = base
    else:
        source_id = banking.fresh_source(ctx, "sync", f"stripe:adjust:{money['id']}:{day}:{rows[0]['id']}")
    done = posting.post_entry(
        ctx.c,
        {
            "date": banking.open_day(ctx, day),
            "source": "sync",
            "source_id": source_id,
            "memo": f"Stripe sales and fees, {day}",
            "lines": banking.vendor_lines(ctx, lines),
        },
        at=ctx.at,
        roles=roles,
    )
    banking.mark_posted(ctx, [str(r["id"]) for r in rows], str(done["entry_id"]))


def _carried(ctx: Ctx, raw: Mapping[str, Any]) -> list[Share]:
    """The counter lines a summarized sale carries: the ones its posting rule set, else its gross to income."""
    lines = raw.get(COUNTER)
    if not lines:
        gross, _ = F.stripe_parts(raw)
        return [(_income(ctx).id, -gross, {}, "")]
    return [
        (str(account), int(amount), {str(k): str(v) for k, v in dict(tags).items()}, str(contact))
        for account, amount, tags, contact in lines
    ]


# ------------------------------------------------------------------------------------------------ refunds and disputes
def _unwind(ctx: Ctx, row: Any, money: Any, t: F.FeedTxn, gross: int, fee: int) -> None:
    """A refund or dispute reverses its sale, and a refund failure restores the refund it names. What the sale's settlements
    take back reopens each document they paid, through that document's control account. The rest reverses the sale's own
    counter lines in proportion, its fee is an expense, and the balance takes the net. A sale or refund that has not
    arrived yet waits as new."""
    fid = str(row["id"])
    link = str(t.raw.get("link") or "")
    if not link:
        # Not about a sale (an adjustment for anything else): Stripe suspense, asked about once per kind.
        _ordinary(ctx, row, money, t, gross, _line(ctx, money, SUSPENSE_LINE), unmapped=True)
        return
    original = SK.stripe_source(ctx.c, str(money["id"]), F.STRIPE_CHARGES, link)
    if original is None:
        return
    counter = _counter(ctx, original)
    if counter is None:
        return
    if not counter:
        _ask(ctx, fid, "the sale it names has no lines to reverse")
        return
    given = SK.stripe_given(ctx.c, str(money["id"]), F.STRIPE_UNWINDS, link)
    if gross < 0:
        shares = _shares(ctx, original, gross, given)
    else:
        # A restore undoes exactly the refund it names, so it gives back what that refund gave, and nothing more.
        source = str(t.raw.get("source") or "")
        if not source:
            _ask(ctx, fid, "it names no refund to restore")
            return
        # A refund fails once. A repeat of a failure already undone changes nothing, so the row is recorded and left.
        if SK.stripe_restored(ctx.c, str(money["id"]), F.STRIPE_UNWINDS, source):
            SK.update(ctx.c, "fin_feed_txns", fid, {"status": "ignored", "updated_at": ctx.at})
            return
        failed = SK.stripe_reversal(ctx.c, str(money["id"]), F.STRIPE_UNWINDS, source)
        if failed is None:
            return
        shares = _restores(ctx, original, failed)
    # The plain part is what this refund takes from the sale itself: the refunds so far, less what settlements gave back.
    before = SK.stripe_refunded(ctx.c, str(money["id"]), F.STRIPE_UNWINDS, link) - sum(given.values())
    plain = -gross - sum(move for _, move in shares)
    lines = [
        banking.feed_line(account, amount, tags, contact)
        for account, amount, tags, contact in reversal_shares(counter, before, before + plain)
    ]
    lines += [_reopened(ctx, s, move) for s, move in shares if move]
    if fee:
        lines.append(banking.feed_line(_fees(ctx).id, fee))
    entry = banking.post_row(ctx, fid, t, lines, _gl_of(ctx, money).id, [])
    banking.mark_posted(ctx, [fid], entry)
    gave = _give_back(ctx, row, shares, entry)
    if gave:
        raw = {**SK.loads(row["raw"]), GAVE: gave}
        SK.update(ctx.c, "fin_feed_txns", fid, {"raw": SK.dump(raw), "updated_at": ctx.at})


def _shares(ctx: Ctx, original: Any, gross: int, given: Mapping[str, int]) -> list[tuple[Any, int]]:
    """What each settlement of the refunded sale gives back for this refund. A refund shares out over what each
    settlement still holds after the refunds before it, so a settlement made later takes none of an earlier refund, and
    nothing goes past what a settlement received."""
    live = SAP.settlements_from(ctx.c, "feed", str(original["id"]))
    remaining = [max(int(s["amount"]) - max(given.get(str(s["id"]), 0), 0), 0) for s in live]
    return list(zip(live, _allocate(min(-gross, sum(remaining)), remaining), strict=True))


def _restores(ctx: Ctx, original: Any, failed: Any) -> list[tuple[Any, int]]:
    """What a restore takes back from each settlement: exactly what the refund it undoes gave that settlement (kept on
    that refund as `gave`). A refund that gave nothing back restores nothing, whatever the other refunds gave."""
    gave = cast(Mapping[str, int], cast(Mapping[str, Any], SK.loads(failed["raw"])).get(GAVE) or {})
    live = SAP.settlements_from(ctx.c, "feed", str(original["id"]))
    return [(s, -int(gave.get(str(s["id"]), 0))) for s in live]


def _reopened(ctx: Ctx, settlement: Any, move: int) -> dict[str, object]:
    """The line that owes a settled document again: its control account takes what the settlement gave back, the way
    the settlement moved it (a receivable is a debit, a payable a credit), so the books match the document."""
    kind = str(settlement["to_kind"])
    doc = SAP.get(ctx.c, SAP.DOCS[kind][0], str(settlement["to_id"]))
    return banking.feed_line(
        documents.control(ctx, kind).id, -documents.SIGN[kind] * move, {}, str(doc[f"{documents.CONTACT_OF[kind]}_id"])
    )


def _give_back(ctx: Ctx, row: Any, shares: Sequence[tuple[Any, int]], entry: str) -> dict[str, int]:
    """Each document a settlement gave back owes that much again: a negative settlement from the refund's row, on its
    entry. Returns what this refund gave each settlement, kept on the refund as `gave`."""
    gave: dict[str, int] = {}
    for s, move in shares:
        if move:
            gave[str(s["id"])] = move
            documents.settle(
                ctx,
                str(s["to_kind"]),
                str(s["to_id"]),
                amount=-move,
                day=str(row["txn_date"]),
                from_kind="feed",
                from_id=str(row["id"]),
                entry_id=entry,
            )
    return gave


def _counter(ctx: Ctx, original: Any) -> list[Share] | None:
    """The counter lines a sale posted (negative), to be reversed. A summarized sale has no lines of its own (the day's
    entry is shared), so its carried lines are what it posted to. None while the sale is not posted yet."""
    raw = SK.loads(original["raw"])
    if raw.get(SUMMARY):
        return _carried(ctx, raw)
    if not original["entry_id"]:
        return None
    return [
        (line.account_id, line.amount, dict(line.tags), line.contact_id)
        for _, line in SL.entry_lines(ctx.c, str(original["entry_id"]))
        if line.role != L.MONEY_ROLE and line.amount < 0
    ]


def reversal_shares(counter: Sequence[Share], before: int, now: int) -> list[Share]:
    """The counter lines a refund reverses: each line's share of what the sale has refunded in all, so far, less its
    share before this refund. The shares are cumulative, so separate refunds add up to the same as one, to the cent.
    Counter lines are credits, so a refund debits them."""
    weights = [abs(amount) for _, amount, _, _ in counter]
    out: list[Share] = []
    for (account, amount, tags, contact), new, old in zip(
        counter, _allocate(now, weights), _allocate(before, weights), strict=True
    ):
        part = (new - old) if amount < 0 else (old - new)
        if part:
            out.append((account, part, tags, contact))
    return out


def _allocate(total: int, weights: Sequence[int]) -> list[int]:
    """Each weight's share of `total` in whole cents, by largest remainder: the floors first, then the cents left over go
    to the largest fractions, earlier weights first. The shares add up to `total` exactly."""
    base = sum(weights)
    if not base:
        return [0] * len(weights)
    shares = [total * w // base for w in weights]
    left = total - sum(shares)
    for i in sorted(range(len(weights)), key=lambda i: (-(total * weights[i] % base), i))[:left]:
        shares[i] += 1
    return shares


# ------------------------------------------------------------------------------------------------ payouts
def _payout(ctx: Ctx, row: Any, money: Any, t: F.FeedTxn) -> None:
    """The balance paid out, on the payout's day: its gross (what the bank receives) is in transit until a deposit of it
    arrives within MATCH_DAYS (or has already), and an instant payout's fee is a fee. Only a deposit that looks like
    Stripe's clears it."""
    fid = str(row["id"])
    gross, fee = F.stripe_parts(t.raw)
    lines = [banking.feed_line(_transit(ctx).id, -gross)] + ([banking.feed_line(_fees(ctx).id, fee)] if fee else [])
    entry = banking.post_row(ctx, fid, t, lines, _gl_of(ctx, money).id, [])
    banking.mark_posted(ctx, [fid], entry)
    start, end = _window(t.txn_date)
    found = SK.stripe_deposits(ctx.c, ctx.book.id, start=start, end=end, amount=-gross, most=WAITING_MOST)
    if len(found) > 1:
        _ask(ctx, fid, "several bank deposits could be this payout", "ambiguous")
    elif found:
        _clear(ctx, row, found[0], SK.get(ctx.c, "fin_money_accounts", str(found[0]["money_account_id"])))


def _payout_back(ctx: Ctx, row: Any, money: Any, t: F.FeedTxn) -> None:
    """A payout the bank or Stripe sent back to the balance: its transit amount returns. When it returns an instant
    payout's fee with it, the part past the payout's gross (at most that fee) comes off fees, so transit returns only
    what it holds. A payout already cleared at the bank cannot be returned by this path, so a person is asked. A payout
    not yet here waits as new."""
    fid = str(row["id"])
    link = str(t.raw.get("link") or "")
    payout = SK.stripe_source(ctx.c, str(money["id"]), ("payout",), link) if link else None
    if payout is None:
        return
    if SK.stripe_cleared(ctx.c, str(payout["id"])):
        _ask(ctx, fid, "its payout already reached the bank", "cleared")
        return
    gross, fee = F.stripe_parts(SK.loads(payout["raw"]))
    fee_back = t.amount + gross if 0 < t.amount + gross <= fee else 0  # gross is negative: past it is the fee
    lines = [banking.feed_line(_transit(ctx).id, -(t.amount - fee_back))]
    if fee_back:
        lines.append(banking.feed_line(_fees(ctx).id, -fee_back))
    entry = banking.post_row(ctx, fid, t, lines, _gl_of(ctx, money).id, [])
    banking.mark_posted(ctx, [fid], entry)


def _clear(ctx: Ctx, payout: Any, deposit: Any, bank: Any) -> None:
    """The bank deposit of a payout: Dr the bank account, Cr payouts in transit, one entry for both sides, and the
    deposit is posted by it (the payout posted on its own day already)."""
    amount = int(deposit["amount"])
    day = max(str(payout["txn_date"]), str(deposit["txn_date"]))
    lines = [banking.feed_line(_gl_of(ctx, bank).id, amount), banking.feed_line(_transit(ctx).id, -amount)]
    done = posting.post_entry(
        ctx.c,
        {
            "date": banking.open_day(ctx, day),
            "source": "bank",
            "source_id": banking.fresh_source(ctx, "bank", f"stripe:clear:{payout['id']}"),
            "memo": f"Stripe payout to {bank['name']}"[:200],
            "lines": lines,
        },
        at=ctx.at,
        roles={0: L.MONEY_ROLE},
    )
    banking.mark_posted(ctx, [str(deposit["id"])], str(done["entry_id"]))


# ------------------------------------------------------------------------------------------------ shared
def _txn(row: Any) -> F.FeedTxn:
    """A stored Stripe row as the balance transaction it was taken in from (what settle reads)."""
    return F.FeedTxn(
        provider_id=str(row["provider_id"]),
        account_id="",
        amount=int(row["amount"]),
        txn_date=str(row["txn_date"]),
        status=F.POSTED,
        kind=str(row["kind"]),
        counterparty=str(row["counterparty"] or ""),
        description=str(row["description"] or ""),
        version=int(row["version"]),
        raw=SK.loads(row["raw"]),
    )


def _ask(ctx: Ctx, fid: str, why: str, key: str = "") -> None:
    banking.event(ctx, banking.CATEGORY_EVENT, fid, {"feed_id": fid, "why": why}, key)


def _ask_kind(ctx: Ctx, row: Any, money: Any, kind: str) -> None:
    """One ask per Stripe money account and kind Finance does not map (its subject is the money account, so the event's
    own uniqueness keeps it to one), naming the first row of that kind. The rows post to Stripe suspense meanwhile; a
    posting rule for the kind takes the rows after it."""
    fid = str(row["id"])
    why = f"Finance does not map Stripe {kind or 'unnamed'} balance transactions: they post to Stripe suspense"
    banking.event(
        ctx, banking.CATEGORY_EVENT, str(money["id"]), {"feed_id": fid, "why": why, "kind": kind}, f"kind:{kind}"
    )


def _window(day: str) -> tuple[str, str]:
    d = dates.day(day)
    return (d - timedelta(days=banking.MATCH_DAYS)).isoformat(), (d + timedelta(days=banking.MATCH_DAYS)).isoformat()


def _gl_of(ctx: Ctx, money: Any) -> L.Account:
    account = ctx.accounts.get(str(money["account_id"] or ""))
    if account is None:
        raise invalid("that money account has no account in the books")
    return account


def _income(ctx: Ctx) -> L.Account:
    found = banking.by_code(ctx, INCOME_CODE)
    if found is None:
        raise invalid("the books have no Revenue account")
    return found


def _fees(ctx: Ctx) -> L.Account:
    return banking.by_code(ctx, FEES_CODE) or banking.new_account(ctx, FEES_CODE, FEES_NAME, "expense", "", SYSTEM)


def _line(ctx: Ctx, money: Any, line: Line) -> L.Account:
    """The line a kind of balance activity posts to: the one the connection names (`setting`, when it is still an active
    line of the right type), else an active line of that name and type (any case: the company may have made it), else a
    new one at the first free code from `base`, under the first line of the parent subtype when there is one."""
    setting, base, name, type_, parent = line
    conn = SK.get(ctx.c, "fin_connections", str(money["connection_id"] or "")) if money["connection_id"] else None
    named = str(SK.loads(conn["settings"]).get(setting) or "") if conn is not None and setting else ""
    chosen = ctx.accounts.get(named) if named else None
    if chosen is not None and chosen.active and chosen.type == type_:
        return chosen
    found = next(
        (
            a
            for a in sorted(ctx.accounts.values(), key=lambda a: a.code)
            if a.active and a.type == type_ and a.name.strip().lower() == name.lower()
        ),
        None,
    )
    if found is not None:
        return found
    under = next(
        (
            a
            for a in sorted(ctx.accounts.values(), key=lambda a: a.code)
            if parent and a.subtype == parent and a.type == type_
        ),
        None,
    )
    return banking.new_account(ctx, base, name, type_, "", SYSTEM, under.id if under is not None else "")


def _transit(ctx: Ctx) -> L.Account:
    found = next((a for a in ctx.accounts.values() if a.name == TRANSIT_NAME and a.type == "asset"), None)
    return found or banking.new_account(ctx, TRANSIT_CODE, TRANSIT_NAME, "asset", "", SYSTEM)
