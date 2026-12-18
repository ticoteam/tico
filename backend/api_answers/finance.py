# pyright: strict
"""The answers of the Finance routes (backend/modules/finance/finance_routes.py, finance_ads_routes.py and
bills_address.py): every read is cut to the caller's own view."""

from __future__ import annotations

from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import Field

from ._base import answer


@answer
class FinanceBudgetState(TypedDict):
    amount: int | None
    """Cents: the version in effect on the day read"""
    actual: int | None
    held: int | None
    remaining: int | None
    pct: str | None
    """Share used, a decimal in a string; null when cut"""
    crossed_warn: bool | None
    at_limit: bool | None
    period_start: str
    period_end: str
    excluded: bool
    pace_end: int | None
    """Cents: the period's spend at today's daily rate (month and quarter budgets)"""
    spent_from: Literal["books", "platform", "mixed"]
    """Where an ad budget's actual comes from: the books, the ad platform's daily spend or both (by month)"""
    as_of: str | None
    """The ad platforms' last import, when their spend counts"""
    reported: int | None
    """Cents: an ad budget's platform spend shown beside actual and never in it (its vendor is not the platform's own contact, so nothing is swapped); null otherwise"""


@answer
class FinanceBudgetRow(TypedDict):
    id: str
    name: str
    period: Literal["month", "quarter", "year", "once"]
    account_id: str | None
    catch_all: bool
    team: str
    """"" for none"""
    teammate: str
    """"" for none"""
    vendor: str
    """A contact id, "" for none"""
    parent_id: str | None
    owner: str
    warn_pct: int
    at_limit: Literal["warn", "ask", "decline", "hold_payment"]
    rollover: Literal["none", "unused"]
    active: bool
    platform: str
    """The ad platform the budget's vendor is, "" for none"""
    state: FinanceBudgetState
    card_limits: bool
    """Cards carry limits from this budget"""


@answer
class FinanceBudgets(TypedDict):
    budgets: list[FinanceBudgetRow]
    more: bool
    on: str
    view_version: int


@answer
class FinanceBrief(TypedDict):
    lines: list[str]
    as_of: str
    changed_since: NotRequired[str | None]
    version: int


@answer
class FinanceReportAccount(TypedDict):
    id: str
    code: str
    name: str
    type: str


@answer
class FinanceReportEntries(TypedDict):
    line_id: str
    entry_id: str
    date: str
    account_id: str
    amount: int
    vendor: str
    """The vendor's contact id, "" for none"""
    vendor_name: str
    description: str
    memo: str
    """A bank row's own words"""
    source: Literal["manual", "import", "bank", "card", "bill", "invoice", "payment", "usage", "sync"]
    status: Literal["posted", "reversed"]
    reverses: str | None
    tags: dict[str, str]


@answer
class FinanceReport(TypedDict):
    account: FinanceReportAccount
    start: str
    end: str
    view_version: int
    total: int | None
    """Cents; null when the line is hidden"""
    excluded: bool
    vendor: str | None
    by_vendor: list[FinanceLineGroup]
    by_team: list[FinanceLineGroup]
    by_teammate: list[FinanceLineGroup]
    entries: list[FinanceReportEntries]
    more: bool


@answer
class FinanceLineGroup(TypedDict):
    key: str
    """" other" for the rows past top_n, " unattributed" for none"""
    label: str
    amount: int
    count: NotRequired[int]
    """The Other row only: how many it folds"""


@answer
class FinancePnlColumns(TypedDict):
    start: str
    end: str
    label: str
    state: Literal["past", "current", "future"]


@answer
class FinancePnlFilter(TypedDict):
    teams: list[str]
    teammates: list[str]
    who: Literal["both", "bots", "people"]
    unattributed: bool


@answer
class FinancePnlRows(TypedDict):
    account_id: str
    code: str
    name: str
    type: str
    parent_id: str
    private: bool
    section: Literal["revenue", "cost_of_revenue", "operating", "other"]
    actual: list[int] | None
    total: int | None
    budget: list[int | None] | None
    projection: list[int] | None


@answer
class FinancePnlTeammates(TypedDict):
    teammate: str
    kind: str
    spent: int
    budget: int | None


@answer
class FinancePnl(TypedDict):
    start: str
    end: str
    period: str
    basis: str
    view: str
    team: NotRequired[str | None]
    teammate: NotRequired[str | None]
    budget_as_of: NotRequired[str | None]
    columns: list[FinancePnlColumns]
    filter: NotRequired[FinancePnlFilter]
    rows: list[FinancePnlRows]
    income: list[int]
    expense: list[int]
    net: list[int]
    excluded: bool
    view_version: int
    teammates: NotRequired[list[FinancePnlTeammates]]


@answer
class FinanceBalanceSheetTotals(TypedDict):
    asset: int
    liability: int
    equity: int


@answer
class FinanceBalanceSheetAssetsSourcesDueOut(TypedDict):
    count: int
    amount: int


@answer
class FinanceBalanceSheetAssetsSources(TypedDict):
    money_account_id: str
    name: str
    provider: str
    last4: str | None
    provider_balance: int | None
    balance_as_of: str | None
    due_out: FinanceBalanceSheetAssetsSourcesDueOut


@answer
class FinanceBalanceSheetAssets(TypedDict):
    account_id: str | None
    code: str
    name: str
    subtype: str
    parent_id: str | None
    balance: int
    entry_sources: list[str]
    sources: list[FinanceBalanceSheetAssetsSources]


@answer
class FinanceBalanceSheet(TypedDict):
    as_of: str
    currency: str
    scoped: bool
    view_version: int
    closed_through: str | None
    totals: FinanceBalanceSheetTotals
    assets: list[FinanceBalanceSheetAssets]
    liabilities: list[FinanceBalanceSheetAssets]
    equity: list[FinanceBalanceSheetAssets]


@answer
class FinanceTransactionsRowsVendor(TypedDict):
    id: str
    name: str


@answer
class FinanceTransactionsRows(TypedDict):
    kind: Literal["feed", "entry"]
    id: str
    date: str
    amount: int
    currency: str
    counterparty: NotRequired[str]
    description: NotRequired[str]
    status: NotRequired[str]
    pending: NotRequired[bool]
    card_id: NotRequired[str | None]
    entry_id: NotRequired[str | None]
    reconciled: NotRequired[bool]
    money_account: NotRequired[dict[str, Any] | None]
    lines: NotRequired[list[dict[str, Any]]]
    account_id: NotRequired[str]
    account: NotRequired[str]
    vendor: NotRequired[str | FinanceTransactionsRowsVendor]
    vendor_name: NotRequired[str]
    memo: NotRequired[str]
    source: NotRequired[str]
    reversed: NotRequired[bool]
    tags: NotRequired[dict[str, Any]]


@answer
class FinanceTransactions(TypedDict):
    rows: list[FinanceTransactionsRows]
    next: str | None
    currency: str
    view_version: int


@answer
class FinanceCard(TypedDict):
    id: str
    provider: str
    holder: str
    nickname: str
    last4: str | None
    kind: str
    status: str
    limit: int | None
    limit_interval: str | None
    provider_limit: int | None
    sync_status: str
    currency: str
    money_account_id: str | None
    budget: dict[str, Any] | None
    allocation: int | None
    spent: int | None
    expires_at: str | None
    created_at: str


@answer
class FinanceCards(TypedDict):
    cards: list[FinanceCard]
    next: str | None
    view_version: int


@answer
class FinanceSourcesGroups(TypedDict):
    group: Literal["banks", "cards", "payments", "payroll", "bills_invoices", "tico", "accounting", "manual"]
    name: str
    count: int
    rows: list[FinanceSourceRow]


@answer
class FinanceSources(TypedDict):
    groups: list[FinanceSourcesGroups]
    view_version: int


@answer
class FinanceSourceRowAccount(TypedDict):
    id: str
    code: str
    name: str


@answer
class FinanceSourceSync(TypedDict):
    connection_id: str
    provider: str
    status: str
    last_ok_at: str | None
    last_sync_at: str | None
    last_error: str | None


@answer
class FinanceAccessTeams(TypedDict):
    id: str
    name: str
    parent: str | None
    lead: str | None


@answer
class FinanceAccessTeammatesGrants(TypedDict):
    id: str
    subject_kind: Literal["teammate", "team"]
    subject: str
    what: str
    whose: Literal["own", "team", "company"]
    whose_team: str | None
    account_ids: list[str]
    new_members: bool
    granted_by: str
    expires_at: str | None
    status: str
    live: bool


@answer
class FinanceAccessTeammates(TypedDict):
    teammate: str
    kind: str
    team: str | None
    reports_to: str | None
    default: Literal["everything", "team_expenses", "own_expenses", "none"]
    default_team: str | None
    grants: list[FinanceAccessTeammatesGrants]
    rights: list[str] | None
    attribute: bool | None
    may_grant: bool
    budgets: int


@answer
class FinanceAccessPrivateLines(TypedDict):
    account_id: str
    name: str
    others_see: str
    full_detail: list[str] | None


@answer
class FinanceAccessDefaults(TypedDict):
    manager: str
    member: str
    manager_payroll: str


@answer
class FinanceAccess(TypedDict):
    teams: list[FinanceAccessTeams]
    teammates: list[FinanceAccessTeammates]
    private_lines: list[FinanceAccessPrivateLines]
    defaults: FinanceAccessDefaults
    can_view_as: bool
    can_edit_defaults: bool
    finance_approver: str | None
    """Who approves finance-admin actions, the owner when empty; null for anyone but an owner"""
    view_version: int


@answer
class FinanceActionImpactBudgets(TypedDict):
    budget_id: str
    name: str
    remaining: int | None
    remaining_after: int | None
    excluded: bool


@answer
class FinanceActionImpact(TypedDict):
    budgets: NotRequired[list[FinanceActionImpactBudgets]]


@answer
class FinanceAction(TypedDict):
    status: str
    kind: str
    action_id: NotRequired[str | None]
    code: NotRequired[str]
    reason: NotRequired[str]
    approval_id: NotRequired[str | None]
    approver: NotRequired[str | None]
    """Who the action waits for, when it waits"""
    rule: NotRequired[str]
    dry_run: NotRequired[bool]
    result: NotRequired[dict[str, Any]]
    impact: NotRequired[FinanceActionImpact]


@answer
class FinanceStatementReviewSigns(TypedDict):
    flipped: bool
    by: str


@answer
class FinanceStatementReviewTie(TypedDict):
    opening: int
    added: int
    removed: int
    ends: int
    statement_says: int | None
    off_by: int


@answer
class FinanceStatementReviewRows(TypedDict):
    id: str
    date: str
    description: str
    amount: int
    vendor: FinanceTransactionsRowsVendor
    attribution: dict[str, Any] | None
    status: str


@answer
class FinanceStatementReview(TypedDict):
    token: str
    expires_at: str
    money_account_id: NotRequired[str]
    file_name: NotRequired[str]
    file_format: NotRequired[str]
    start: NotRequired[str]
    end: NotRequired[str]
    card: NotRequired[bool]
    last4: NotRequired[str | None]
    signs: NotRequired[FinanceStatementReviewSigns]
    new: NotRequired[int]
    duplicate: NotRequired[int]
    tie: FinanceStatementReviewTie
    rows: list[FinanceStatementReviewRows]


@answer
class FinanceTransferFrom(TypedDict):
    id: str
    name: str
    last4: str | None


@answer
class FinanceTransferTo(TypedDict):
    id: str
    name: str
    last4: str | None


@answer
class FinanceTransfers(TypedDict):
    transfers: list[FinanceTransfer]
    next_cursor: str | None


@answer
class FinanceSalesTaxRows(TypedDict):
    period: str
    code: str
    jurisdiction: NotRequired[str]
    taxable_sales: int
    exempt_sales: int
    tax_collected: int
    tax_remitted: NotRequired[int]
    due: int
    due_on: NotRequired[str | None]


@answer
class FinanceSalesTax(TypedDict):
    year: int
    currency: str
    rows: list[FinanceSalesTaxRows]


@answer
class Finance1099Rows(TypedDict):
    vendor_id: str
    vendor: str
    tin_on_file: NotRequired[bool]
    cash_paid: int
    card_paid_excluded: NotRequired[int]
    threshold: NotRequired[int]
    reportable: bool


@answer
class Finance1099(TypedDict):
    year: int
    currency: str
    threshold: int
    due_on: str
    rows: list[Finance1099Rows]


@answer
class FinanceLineAttributionSplits(TypedDict):
    teammate: str
    team: str
    share_bps: int
    amount: int


@answer
class FinanceLineAttributionHistorySplits(TypedDict):
    teammate: str
    team: str
    share_bps: int


@answer
class FinanceLineAttributionHistory(TypedDict):
    id: str
    source: str
    rule_id: str | None
    splits: list[FinanceLineAttributionHistorySplits]
    set_by: str
    set_at: str
    superseded_at: str | None


@answer
class FinanceLineAttribution(TypedDict):
    line_id: str
    source: str
    rule_id: str | None
    rule_name: str | None
    set_by: str | None
    set_at: str | None
    can_change: bool
    tags: dict[str, Any]
    amount: int
    splits: list[FinanceLineAttributionSplits]
    history: list[FinanceLineAttributionHistory]


@answer
class FinanceAttributionRuleMatch(TypedDict):
    kind: str
    id: str
    label: str


@answer
class FinanceAttributionRule(TypedDict):
    id: str
    name: str
    match: FinanceAttributionRuleMatch
    splits: list[FinanceLineAttributionHistorySplits]
    enabled: bool
    apply_from: str | None
    created_by: str
    updated_at: str


@answer
class FinanceAttributionRules(TypedDict):
    rules: list[FinanceAttributionRule]
    can_change: bool


@answer
class FinanceAttributionDimension(TypedDict):
    kind: str
    id: str
    name: str
    lines: int
    amount: int
    rule_id: str | None
    splits: list[FinanceLineAttributionHistorySplits]


@answer
class FinanceAttributionDimensions(TypedDict):
    dimensions: list[FinanceAttributionDimension]
    can_change: bool
    view_version: int


@answer
class FinanceMercuryUser(TypedDict):
    id: str
    name: str
    connection_id: str
    email: str | None
    updated_at: str


@answer
class FinanceMercuryUsers(TypedDict):
    users: list[FinanceMercuryUser]


@answer
class FinanceAdAccount(TypedDict):
    id: str
    tool_id: str
    external_id: str
    name: str
    currency: str
    bot_slug: str | None
    active: bool


@answer
class FinanceAdAccountsImport(TypedDict):
    saved: bool
    enabled: bool
    history_from: str
    account_id: str
    account_name: str
    status: Literal["never", "ok", "reconnect", "failed"]
    last_import_at: str | None
    last_error: str
    run_requested: bool
    every_hours: int


@answer
class FinanceAdAccountsSlotsOptions(TypedDict):
    id: str
    name: str


@answer
class FinanceAdAccountsSlots(TypedDict):
    slot: str
    label: str
    required: bool
    credential_id: str
    options: list[FinanceAdAccountsSlotsOptions]


@answer
class FinanceAdAccountsBooksLines(TypedDict):
    id: str
    code: str
    name: str


@answer
class FinanceAdAccountsElsewhere(TypedDict):
    tool_id: NotRequired[str]
    tool_name: NotRequired[str]
    account: NotRequired[str]
    """The ad account, as its platform shows it"""


@answer
class FinanceAdAccountRow(TypedDict):
    id: str
    external_id: str
    name: str
    currency: str
    bot_slug: str | None
    active: bool
    month_to_date: int


@answer
class FinanceConnectionResult(TypedDict):
    action_id: NotRequired[str | None]
    kind: str
    status: str
    code: NotRequired[str]
    reason: NotRequired[str]
    approver: NotRequired[str | None]
    result: NotRequired[dict[str, Any]]


@answer
class FinanceBillsAddress(TypedDict):
    bills_email: str | None
    inbox_id: str | None


@answer
class FinanceBills(TypedDict):
    bills: list[FinanceDocumentRow]
    next_cursor: str | None
    open: FinanceOpenTotal
    currency: str
    bills_email: str | None
    view_version: int


@answer
class FinanceChartAccountsAttributable(TypedDict):
    team: NotRequired[str]
    teammate: NotRequired[str]


@answer
class FinanceChartAccounts(TypedDict):
    id: str
    number: str
    name: str
    type: str
    subtype: NotRequired[str]
    parent_id: NotRequired[str | None]
    company_wide: NotRequired[bool]
    attributable: NotRequired[list[FinanceChartAccountsAttributable]]


@answer
class FinanceChart(TypedDict):
    accounts: list[FinanceChartAccounts]
    more: bool
    view_version: int


@answer
class FinancePayFromAccounts(TypedDict):
    id: str
    name: str
    provider: NotRequired[str]
    last4: NotRequired[str | None]
    balance: NotRequired[int | None]
    available_balance: NotRequired[int | None]
    balance_as_of: NotRequired[str | None]


@answer
class FinancePayFrom(TypedDict):
    accounts: list[FinancePayFromAccounts]
    currency: str
    view_version: int


@answer
class FinanceFeedExpectedItem(TypedDict):
    settlement_id: str
    kind: str
    document_id: str
    number: str
    contact_id: str
    contact_name: str
    amount: int
    marked_on: str


@answer
class FinanceFeedExpected(TypedDict):
    feed_id: str
    kind: Literal["bill", "invoice"]
    amount: int
    date: str
    expected: list[FinanceFeedExpectedItem]
    more: bool
    view_version: int


@answer
class FinanceInvoices(TypedDict):
    invoices: list[FinanceDocumentRow]
    next_cursor: str | None
    open: FinanceOpenTotal
    currency: str
    view_version: int


@answer
class FinanceOpenTotal(TypedDict):
    count: int
    remaining: int
    more: bool
    aging: FinanceOpenTotalAging


@answer
class FinanceDocumentRowVendor(TypedDict):
    id: NotRequired[str | None]
    name: NotRequired[str | None]


@answer
class FinanceDocumentRowCustomer(TypedDict):
    id: NotRequired[str | None]
    name: NotRequired[str | None]


@answer
class FinanceDocumentRowPayment(TypedDict):
    id: str | None
    status: Literal[
        "queued",
        "sending",
        "awaiting_bank_approval",
        "submitted",
        "settled",
        "returned",
        "failed",
        "canceled",
        "unknown",
        "denied",
        "expired",
        "withdrawn",
    ]
    amount: int
    on: str
    error: str | None


@answer
class FinanceDocumentRow(TypedDict):
    id: str
    kind: Literal["bill", "invoice"]
    number: str
    vendor: NotRequired[FinanceDocumentRowVendor | None]
    customer: NotRequired[FinanceDocumentRowCustomer | None]
    date: str
    due_date: NotRequired[str | None]
    status: str
    currency: str
    total: int
    paid: int
    remaining: int
    aging: NotRequired[str | None]
    days_late: NotRequired[int]
    memo: NotRequired[str]
    entry_id: NotRequired[str | None]
    attachments: NotRequired[int]
    created_by: NotRequired[str]
    created_at: NotRequired[str]
    origin: NotRequired[str]
    approved_by: NotRequired[str | None]
    approved_at: NotRequired[str | None]
    pay_on: NotRequired[str | None]
    payment: NotRequired[FinanceDocumentRowPayment | None]
    """A bill's latest payment: its state, the day it was asked for and why it ended, if it did. No id when the scheduled ask ended before a payment existed (denied, expired, withdrawn or failed)"""
    sent_at: NotRequired[str | None]
    written_off: NotRequired[int]
    payment_link: NotRequired[str | None]
    account: NotRequired[dict[str, Any] | None]
    split: NotRequired[bool]
    team: NotRequired[str | None]
    paid_on: NotRequired[str | None]
    paid_by: NotRequired[str | None]


@answer
class FinanceDocumentAttachments(TypedDict):
    id: str
    file_id: str
    created_by: str
    created_at: str


@answer
class FinanceDocumentLines(TypedDict):
    id: str
    account: dict[str, Any] | None
    amount: int
    description: str
    tags: dict[str, Any]
    taxable: NotRequired[bool]


@answer
class FinanceDocumentSettlements(TypedDict):
    id: str
    from_kind: Literal["payment", "feed", "credit", "account", "expected"]
    from_id: str | None
    amount: int
    settled_on: str
    entry_id: str | None
    voided_at: str | None
    created_by: str


@answer
class FinanceDocumentActions(TypedDict):
    action_id: str
    kind: str
    status: str
    actor: str
    approval_id: str | None
    approval_to: str | None
    rule_id: str | None
    created_at: str


@answer
class FinanceDocument(TypedDict):
    id: str
    kind: Literal["bill", "invoice"]
    number: str
    vendor: NotRequired[FinanceDocumentRowVendor | None]
    customer: NotRequired[FinanceDocumentRowCustomer | None]
    date: str
    due_date: NotRequired[str | None]
    status: str
    currency: str
    total: int
    paid: int
    remaining: int
    aging: NotRequired[str | None]
    days_late: NotRequired[int]
    memo: NotRequired[str]
    entry_id: NotRequired[str | None]
    attachments: list[FinanceDocumentAttachments]
    created_by: NotRequired[str]
    created_at: NotRequired[str]
    origin: NotRequired[str]
    approved_by: NotRequired[str | None]
    approved_at: NotRequired[str | None]
    pay_on: NotRequired[str | None]
    payment: NotRequired[FinanceDocumentRowPayment | None]
    """A bill's latest payment: its state, the day it was asked for and why it ended, if it did. No id when the scheduled ask ended before a payment existed (denied, expired, withdrawn or failed)"""
    sent_at: NotRequired[str | None]
    written_off: NotRequired[int]
    payment_link: NotRequired[str | None]
    account: NotRequired[dict[str, Any] | None]
    split: NotRequired[bool]
    team: NotRequired[str | None]
    paid_on: NotRequired[str | None]
    paid_by: NotRequired[str | None]
    lines: list[FinanceDocumentLines]
    settlements: list[FinanceDocumentSettlements]
    actions: list[FinanceDocumentActions]
    settlement_count: NotRequired[int]
    settlements_more: NotRequired[bool]
    attachment_count: NotRequired[int]
    attachments_more: NotRequired[bool]
    terms_days: NotRequired[int | None]
    schedule: NotRequired[dict[str, Any] | None]
    view_version: NotRequired[int]


@answer
class FinanceContactOwed(TypedDict):
    bills: NotRequired[int]
    invoices: NotRequired[int]


@answer
class FinanceContact(TypedDict):
    id: str
    name: str
    kind: Literal["vendor", "customer", "both"]
    emails: NotRequired[list[str]]
    default_account: NotRequired[dict[str, Any] | None]
    is_1099: NotRequired[bool]
    has_tax_id: NotRequired[bool]
    tax_id_last4: NotRequired[str | None]
    recipient_id: NotRequired[str | None]
    active: bool
    owed: NotRequired[FinanceContactOwed]
    created_at: NotRequired[str]


@answer
class FinanceContacts(TypedDict):
    contacts: list[FinanceContact]
    next_cursor: str | None
    view_version: int


@answer
class FinanceInboxItems(TypedDict):
    kind: Literal[
        "uncategorized",
        "bill_to_enter",
        "unmatched_receipt",
        "missing_receipt",
        "bill_due",
        "invoice_overdue",
        "budget_near_limit",
        "sync_failed",
        "period_ready",
        "unreconciled",
        "bill_email",
    ]
    id: str
    label: str


@answer
class FinanceInbox(TypedDict):
    items: list[FinanceInboxItems]
    counts: dict[str, int]
    more: list[str]
    next_cursor: str | None
    currency: str
    view_version: int


@answer
class FinanceReportOfColumns(TypedDict):
    start: str
    end: str
    label: str


@answer
class FinanceReportOfBudgets(TypedDict):
    id: str
    name: str
    period: Literal["month", "quarter", "year", "once"]
    account_id: str | None
    catch_all: bool
    team: str
    """"" for none"""
    teammate: str
    """"" for none"""
    vendor: str
    """A contact id, "" for none"""
    parent_id: str | None
    owner: str
    warn_pct: int
    at_limit: Literal["warn", "ask", "decline", "hold_payment"]
    rollover: Literal["none", "unused"]
    active: bool
    platform: str
    """The ad platform the budget's vendor is, "" for none"""
    budget: list[int | None]
    actual: list[int] | None
    excluded: bool


@answer
class FinanceReportOf(TypedDict):
    kind: Literal[
        "pnl",
        "pnl_by",
        "balance_sheet",
        "cash_flow",
        "budget_vs_actual",
        "ap_aging",
        "ar_aging",
        "spend_by",
        "campaigns",
        "subscriptions",
    ]
    prior: NotRequired[dict[str, Any]]
    columns: NotRequired[list[FinanceReportOfColumns]]
    budgets: NotRequired[list[FinanceReportOfBudgets]]
    """budget_vs_actual: each budget's amount and spend per column (cents); actual is null for a budget over private lines the caller cannot see"""


@answer
class FinanceOrderRowContact(TypedDict):
    id: str
    name: str


@answer
class FinanceOrderRow(TypedDict):
    id: str
    number: str
    contact: FinanceOrderRowContact
    date: str
    status: str
    currency: str
    total: int
    memo: str


@answer
class Estimates(TypedDict):
    estimates: list[FinanceOrderRow]
    next_cursor: str | None


@answer
class Locations(TypedDict):
    locations: list[Location]
    next_cursor: str | None


@answer
class Location(TypedDict):
    id: str
    name: str
    kind: str
    parent_id: NotRequired[str | None]
    address: dict[str, Any]
    archived_at: NotRequired[str | None]


@answer
class Items(TypedDict):
    items: list[Item]
    next_cursor: str | None


@answer
class ItemOne(TypedDict):
    item: Item


@answer
class Item(TypedDict):
    id: str
    name: str
    sku: str
    kind: Literal["service", "inventory", "non_inventory", "bundle", "category"]
    unit: str
    price: NotRequired[int | None]
    currency: str
    archived_at: NotRequired[str | None]
    income_account_id: NotRequired[str | None]
    expense_account_id: NotRequired[str | None]
    asset_account_id: NotRequired[str | None]


@answer
class Projects(TypedDict):
    projects: list[Project]
    next_cursor: str | None


@answer
class ProjectOne(TypedDict):
    project: Project


@answer
class Project(TypedDict):
    id: str
    name: str
    customer_id: NotRequired[str | None]
    status: Literal["open", "closed"]
    archived_at: NotRequired[str | None]


@answer
class FinanceSearchResults(TypedDict):
    kind: Literal[
        "entry", "feed", "bill", "invoice", "contact", "rule", "card", "item", "location", "project", "vendor"
    ]
    id: str
    label: str


@answer
class FinanceSearch(TypedDict):
    results: list[FinanceSearchResults]
    next_cursor: str | None
    currency: str
    view_version: int


@answer
class FinanceUnattributedLines(TypedDict):
    id: str
    date: str
    entry_id: str
    account: FinanceSourceRowAccount
    amount: int
    description: str
    memo: str
    vendor: FinanceTransactionsRowsVendor
    source: str


@answer
class FinanceUnattributed(TypedDict):
    lines: list[FinanceUnattributedLines]
    next_cursor: NotRequired[str | None]
    start: str
    end: str
    as_of: str
    currency: NotRequired[str]
    view_version: int


@answer
class FinanceSubscriptionRowCard(TypedDict):
    id: NotRequired[str]
    name: NotRequired[str]


@answer
class FinanceSubscriptionRowAttribution(TypedDict):
    to: str
    share: float


@answer
class FinanceSubscriptionRow(TypedDict):
    id: str
    vendor: FinanceTransactionsRowsVendor
    status: str
    cadence: str
    amount: int
    monthly: int
    seats: NotRequired[int | None]
    next_charge_on: str | None
    card: FinanceSubscriptionRowCard | None
    attribution: list[FinanceSubscriptionRowAttribution]
    source: NotRequired[str]
    as_of: NotRequired[str]


@answer
class FinanceSubscriptions(TypedDict):
    rows: list[FinanceSubscriptionRow]
    monthly_total: int
    as_of: str


@answer
class FinanceCampaignAdAccount(TypedDict):
    id: str
    name: str


@answer
class FinanceCampaignOwner(TypedDict):
    team: str
    teammate: str
    inherited: bool


@answer
class FinanceCampaignMonth(TypedDict):
    spend: int
    clicks: int
    conversions: float
    per_conversion: int | None


@answer
class FinanceCampaign(TypedDict):
    id: str
    name: str
    platform: str
    ad_account: FinanceCampaignAdAccount
    owner: FinanceCampaignOwner
    month: FinanceCampaignMonth
    as_of: str


@answer
class FinanceCampaigns(TypedDict):
    month: str
    campaigns: list[FinanceCampaign]
    totals: FinanceCampaignMonth
    as_of: str


@answer
class FinanceReceiptsRowsFile(TypedDict):
    id: str
    name: str


@answer
class FinanceReceiptsRowsRead(TypedDict):
    amount: int | None
    date: str | None
    vendor: FinanceTransactionsRowsVendor | None


@answer
class FinanceReceiptsRowsMatchFeed(TypedDict):
    id: str
    date: str
    amount: int
    description: str


@answer
class FinanceReceiptsRowsMatch(TypedDict):
    feed: FinanceReceiptsRowsMatchFeed
    confidence: float | None


@answer
class FinanceReceiptsRows(TypedDict):
    id: str
    file: FinanceReceiptsRowsFile
    read: FinanceReceiptsRowsRead
    match: FinanceReceiptsRowsMatch | None
    status: str
    as_of: str


@answer
class FinanceReceipts(TypedDict):
    rows: list[FinanceReceiptsRows]
    next: str | None
    as_of: str


@answer
class FinanceMetric(TypedDict):
    name: str
    value: int | str | None
    unit: Literal["minor", "percent", "months", "count", "days"]
    as_of: str
    data_as_of: NotRequired[str | None]
    stale: NotRequired[bool]
    currency: NotRequired[str]
    view_version: NotRequired[int]


@answer
class FinanceCloseChecklistChecks(TypedDict):
    key: str
    ok: bool
    label: str


@answer
class FinanceCloseChecklist(TypedDict):
    month: str
    start: str
    end: str
    status: str
    ready: bool
    checks: list[FinanceCloseChecklistChecks]
    view_version: int


@answer
class FinanceActionKind(TypedDict):
    kind: str
    words: str
    live: bool


@answer
class FinanceActionKindsFields(TypedDict):
    name: str
    type: str
    required: bool
    words: str


@answer
class FinanceActionKinds(TypedDict):
    kinds: NotRequired[list[FinanceActionKind]]
    kind: NotRequired[str]
    words: NotRequired[str]
    right: NotRequired[str]
    live: NotRequired[bool]
    fields: NotRequired[list[FinanceActionKindsFields]]


FinanceSourceRow = answer(
    TypedDict(
        "FinanceSourceRow",
        {
            "id": str,
            "kind": Annotated[
                str,
                Field(
                    description="A money account's kind (bank, card_program, stripe, gateway_credit...), or connection, usage, inbox, documents or entries"
                ),
            ],
            "name": str,
            "subtype": NotRequired[str],
            "provider": NotRequired[str],
            "last4": NotRequired[str | None],
            "holds_cash": NotRequired[bool],
            "balance": NotRequired[int | None],
            "available_balance": NotRequired[int | None],
            "currency": NotRequired[str | None],
            "balance_as_of": NotRequired[str | None],
            "status": NotRequired[str],
            "account": NotRequired[
                Annotated[
                    FinanceSourceRowAccount | None, Field(description="The balance-sheet line a money account books to")
                ]
            ],
            "connection_id": NotRequired[str | None],
            "sync": NotRequired[FinanceSourceSync | None],
            "mirror": NotRequired[
                Annotated[
                    Literal["native", "mirror", "exporting", "reconnect"],
                    Field(
                        description="A books connection: native, the book's mirror, exporting until its export went out, or reconnect while its grant is not working"
                    ),
                ]
            ],
            "entries": NotRequired[int],
            "connected": NotRequired[bool],
            "address": NotRequired[str],
            "bills": NotRequired[int],
            "invoices": NotRequired[int],
            "manual": NotRequired[int],
            "import": NotRequired[int],
        },
    )
)


FinanceTransfer = answer(
    TypedDict(
        "FinanceTransfer",
        {
            "id": str,
            "status": Literal["queued", "submitted", "unknown", "failed", "posted", "canceled"],
            "amount": int,
            "currency": str,
            "memo": NotRequired[str],
            "from": FinanceTransferFrom,
            "to": FinanceTransferTo,
            "created_by": NotRequired[str],
            "created_at": NotRequired[str],
            "settled_at": NotRequired[str | None],
            "last_error": NotRequired[str | None],
        },
    )
)


FinanceAdAccounts = answer(
    TypedDict(
        "FinanceAdAccounts",
        {
            "tool_id": str,
            "tool_name": str,
            "platform": Literal["google_ads", "meta_ads"],
            "platform_label": str,
            "import": FinanceAdAccountsImport,
            "slots": list[FinanceAdAccountsSlots],
            "books_lines": list[FinanceAdAccountsBooksLines],
            "elsewhere": Annotated[
                FinanceAdAccountsElsewhere | None,
                Field(
                    description="One of this tool's ad accounts another enabled import already reads (one import per ad account), so this one can't be switched on; null when none"
                ),
            ],
            "month": str,
            "month_label": str,
            "accounts": list[FinanceAdAccountRow],
        },
    )
)


FinanceOpenTotalAging = answer(
    TypedDict(
        "FinanceOpenTotalAging",
        {
            "current": int,
            "1_30": int,
            "31_60": int,
            "61_90": int,
            "over_90": int,
        },
    )
)
