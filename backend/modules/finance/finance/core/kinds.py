"""Action kinds (spec §5): which are live, the right each needs, the approval kind each would ask under, and the
phase-0 default gates that stand in for gate rules (§6.4) until the rules engine arrives."""

from collections.abc import Collection
from dataclasses import dataclass

from . import rights as R
from .org import SYSTEM, Org

# Every §5 kind, plus right_grant / right_revoke, which §7.4 needs and §5 does not list.
ALL = (
    "categorize",
    "journal",
    "reconcile",
    "close_period",
    "reopen_period",
    "bill_create",
    "bill_update",
    "bill_approve",
    "bill_schedule",
    "bill_unschedule",
    "bill_mark_paid",
    "bill_void",
    "invoice_create",
    "invoice_send",
    "invoice_remind",
    "invoice_record_payment",
    "invoice_write_off",
    "invoice_void",
    "invoice_delivery",
    "payment_create",
    "payment_cancel",
    "recipient_add",
    "card_create",
    "card_update_limit",
    "card_freeze",
    "card_unfreeze",
    "card_cancel",
    "card_resolve",
    "card_save",
    "card_unsave",
    "reconcile_undo",
    "connection_create",
    "payment_settings",
    "budget_create",
    "budget_update",
    "allocation_set",
    "projection_set",
    "view_grant",
    "view_revoke",
    "private_lines_set",
    "rule_create",
    "rule_update",
    "rule_disable",
    "rule_enable",
    "rule_test",
    "contact_create",
    "contact_update",
    "account_create",
    "account_update",
    "right_grant",
    "right_revoke",
    # not in §5: the Finance tab's Access and Sources pages (§12), attaching receipts and documents (§8.4), and
    # linking a bank row to payments marked paid when the automatic match cannot tell which (feed_match)
    "view_defaults_set",
    "connection_sync",
    "connection_disconnect",
    "connection_map",
    "connection_settings",
    "attach",
    "books_disconnect",
    "bills_address_set",
    "finance_approver_set",
    "feed_match",
    "mirror_start",
    "mirror_stop",
    "mirror_tags",
    "mirror_xero_location",
    "tax_jurisdiction_add",
    "tax_remit",
    "import_raw_totals",
    # shared records (backend/records): items, locations and projects
    "item_create",
    "item_update",
    "location_create",
    "location_update",
    "project_create",
    "project_update",
    # purchase orders and estimates (backend/modules/finance/finance/purchasing.py)
    "po_create",
    "po_send",
    "po_approve",
    "po_close",
    "po_void",
    "estimate_create",
    "estimate_send",
    "estimate_accept",
    "estimate_decline",
    "estimate_convert",
    # prepaid expenses: one month of a prepaid bill line comes out as expense (backend/modules/finance/finance/prepaids.py)
    "prepaid_amortize",
    # Gateway credit: bank money onto the prepaid asset usage draws down (backend/modules/finance/finance/topups.py)
    "gateway_topup",
    # attribution: which teammates and teams a posted P&L line counts for, with shares (backend/modules/finance/finance/attribution.py)
    "attribute",
    "attribute_undo",
    "attribution_rule_set",
    "attribution_rule_delete",
    "attribution_map",
    # ad campaigns: the teammate or team a campaign's spend counts for (backend/modules/finance/finance/campaigns.py)
    "campaign_owner_set",
    "campaign_owner_undo",
    # subscriptions: confirm a suggested recurring charge, or put back what it was (backend/modules/finance/finance/subscriptions.py)
    "subscription_confirm",
    "subscription_undo",
    # vendor identity: one vendor per merchant (backend/modules/finance/finance/vendors.py)
    "vendor_merge",
    "vendor_unmerge",
    # statement uploads: a CSV or OFX statement for a bank or card account (backend/modules/finance/finance/statement_upload.py)
    "statement_post",
    "statement_undo",
    # a bank or card Tico cannot connect, for statement uploads (backend/modules/finance/finance/banking.py money_account_add)
    "money_account_add",
    # receipts: a Library file read and matched to a bank or card row (backend/modules/finance/finance/receipts.py)
    "receipt_read",
    "receipt_match",
    "receipt_match_undo",
)
# The kinds not yet carried out: listed (act help says so) and refused with not_available. Every kind is live today.
NOT_LIVE: frozenset[str] = frozenset()
LIVE = tuple(k for k in ALL if k not in NOT_LIVE)
NEEDS: dict[str, str | tuple[str, ...]] = {
    "journal": R.BOOK,
    "categorize": R.BOOK,
    "account_create": R.BOOK,
    "account_update": R.BOOK,
    "close_period": R.BOOK,
    "reopen_period": R.BOOK,
    "budget_create": R.BUDGETS,
    "budget_update": R.BUDGETS,
    "allocation_set": R.BUDGETS,
    "projection_set": R.BUDGETS,
    "reconcile": R.BOOK,
    "reconcile_undo": R.BOOK,
    "card_create": R.CARDS,
    "card_update_limit": R.CARDS,
    "card_freeze": R.CARDS,
    "card_unfreeze": R.CARDS,
    "card_cancel": R.CARDS,
    "card_resolve": R.CARDS,
    "card_save": R.CARDS,
    "card_unsave": R.CARDS,
    "recipient_add": R.PAY,
    "payment_create": R.PAY,
    "payment_cancel": R.PAY,
    "rule_create": R.RULES,
    "rule_update": R.RULES,
    "rule_enable": R.RULES,
    "rule_disable": R.RULES,
    "rule_test": R.RULES,
    # phase 2: contacts are payables' or receivables' (the planner asks for the right the contact's kind needs)
    "contact_create": (R.AP, R.AR),
    "contact_update": (R.AP, R.AR),
    "bill_create": R.AP,
    "bill_update": R.AP,
    "bill_approve": R.AP,
    "bill_schedule": R.AP,
    "bill_unschedule": R.AP,
    "bill_mark_paid": R.AP,
    "bill_void": R.AP,
    "invoice_create": R.AR,
    "invoice_send": R.AR,
    "invoice_remind": R.AR,
    "invoice_delivery": R.AR,
    "invoice_record_payment": R.AR,
    "invoice_write_off": R.AR,
    "invoice_void": R.AR,
    "attach": (R.BOOK, R.AP, R.AR),
    "feed_match": (R.AP, R.AR),
    "mirror_start": R.BOOK,
    "mirror_stop": R.BOOK,
    "mirror_tags": R.BOOK,
    "mirror_xero_location": R.BOOK,
    "prepaid_amortize": R.BOOK,
    "gateway_topup": R.BOOK,
    "tax_jurisdiction_add": R.BOOK,
    "tax_remit": R.AP,
    "import_raw_totals": R.BOOK,
    "item_create": R.BOOK,
    "item_update": R.BOOK,
    "location_create": R.BOOK,
    "location_update": R.BOOK,
    "project_create": R.BOOK,
    "project_update": R.BOOK,
    "po_create": R.AP,
    "po_send": R.AP,
    "po_approve": R.AP,
    "po_close": R.AP,
    "po_void": R.AP,
    "estimate_create": R.AR,
    "estimate_send": R.AR,
    "estimate_accept": R.AR,
    "estimate_decline": R.AR,
    "estimate_convert": R.AR,
    "attribute": R.ATTRIBUTION,
    "attribute_undo": R.ATTRIBUTION,
    "attribution_rule_set": R.ATTRIBUTION,
    "attribution_rule_delete": R.ATTRIBUTION,
    "attribution_map": R.ATTRIBUTION,
    "campaign_owner_set": R.ATTRIBUTION,
    "campaign_owner_undo": R.ATTRIBUTION,
    "subscription_confirm": R.BOOK,
    "subscription_undo": R.BOOK,
    "vendor_merge": R.BOOK,
    "vendor_unmerge": R.BOOK,
    "statement_post": R.BOOK,
    "statement_undo": R.BOOK,
}
# Kinds whose authority is a who-may rule rather than a right: grants, privacy, rights.
ADMIN_ONLY = (
    "private_lines_set",
    "right_grant",
    "right_revoke",
    "connection_create",
    "connection_sync",
    "connection_disconnect",
    "connection_map",
    "connection_settings",
    "money_account_add",
    "books_disconnect",
    "bills_address_set",
)
# Only the owner turns direct send on or off for the company (§9) and sets what each role sees by default (§7.5).
OWNER_ONLY = ("payment_settings", "view_defaults_set", "mirror_tags", "mirror_xero_location", "finance_approver_set")
# System work may freeze cards at a budget's cutoff and lift those freezes once the budgets have room (§6.4 rule 4,
# §8.2), and nothing else card-side.
SYSTEM_KINDS = ("card_freeze", "card_unfreeze")
SPEND = ("payment_create",)
# Resolved values kept on the stored action only: a fingerprint of a hidden total must not reach an approval, a
# rule test or anything a requester reads. Drift still compares it, from the stored body.
SERVER_ONLY_KEYS = frozenset({"raise_check"})


@dataclass(frozen=True)
class Gate:
    """What the default gates say: `allow`, or `needs_approval` from `who` (owner | finance_admin | manager |
    budget_owner), with the rule that said it. `person` is the one `budget_owner` names: the parent budget's owner."""

    outcome: str
    who: str = ""
    rule: str = ""
    person: str = ""


ALLOW = Gate("allow")


def authority(org: Org, actor: str, kind: str, held: Collection[str]) -> Gate | None:
    """The right check. None: the actor may ask. A Gate: they may not ask outright, only request through it (a
    teammate without `finance.budgets` requests and their manager approves, §4.4). Raises nothing; the caller turns
    a missing right with no fallback into a denial (returned as Gate("deny"))."""
    if actor == SYSTEM and kind in SYSTEM_KINDS:
        return None
    if kind in OWNER_ONLY:
        return None if org.owner and actor == org.owner else Gate("deny", rule="right:owner")
    if kind in ADMIN_ONLY:
        if not R.is_admin(org, actor, held):
            return Gate("deny", rule="right:finance.admin")
        return Gate("needs_approval", "owner", "default:bot-admin") if actor in org.bots else None
    need = NEEDS.get(kind)
    if need is None:
        return None
    anyof = need if isinstance(need, tuple) else (need,)
    if any(R.has(org, actor, x, held) for x in anyof):
        return None
    right = anyof[0]
    if right == R.BUDGETS and actor != SYSTEM:
        return Gate("needs_approval", "manager", "default:budget-request")
    return Gate("deny", rule=f"right:{right}")


def default_gate(org: Org, actor: str, kind: str) -> Gate:
    """The code's floor under the defaults (gates.FIXED): closing or reopening a period, and importing history,
    asks the owner (unless the owner asks, §6.4 rule 6); a bot settling a cut-off card creation (card_resolve) asks a
    finance admin, and so does a bot recording where its card is saved (§8.3: a person saves the card on the vendor's
    account). The seeded gate rules (gates.DEFAULTS) say the same for closing, and the others are editable rules."""
    owner = bool(org.owner) and actor == org.owner
    if kind in ("close_period", "reopen_period") and not owner and actor != SYSTEM:
        return Gate("needs_approval", "owner", "default:close")
    if kind in ("mirror_start", "mirror_stop") and not owner and actor != SYSTEM:
        return Gate("needs_approval", "owner", "default:mirror")
    if kind == "import_raw_totals" and not owner and actor != SYSTEM:
        return Gate("needs_approval", "owner", "default:raw-import")
    if actor in org.bots and kind == "card_resolve":
        # Whether Mercury issued a cut-off card is a person's call: a bot's answer waits for a finance admin.
        return Gate("needs_approval", "finance_admin", "default:bot-card-resolve")
    if actor in org.bots and kind in ("card_save", "card_unsave"):
        return Gate("needs_approval", "finance_admin", "default:bot-card-vendor")
    if actor in org.bots and kind in ("invoice_remind", "invoice_send"):
        # An invoice email, or a reminder at a late stage (remind_gate), goes out under a Tico send approval a person
        # gives (finance/delivery.py). A rule can make a gate stricter but never looser (gating.stricter), so this ask
        # stands: a bot's email waits for a finance admin.
        return Gate("needs_approval", "finance_admin", "default:bot-invoice-email")
    return ALLOW


# Tico's fixed reminder at these stages (days late) needs no Finance OK, from a bot or a person: it states the invoice's
# own facts and no consequence, and goes out under the company's sending policy (delivery.issue). From FINAL_DAYS_LATE
# on, an invoice is at the final notice: any reminder then, whatever stage was asked (a day-30 task first run on day
# 65), keeps a bot's ask of a finance admin and its email waits for a person's OK.
EARLY_REMIND_STAGES = (1, 7, 30)
FINAL_DAYS_LATE = 60


def remind_held(stage: int, days_late: int) -> bool:
    """Whether a reminder's email waits for a person's OK: a late stage, or an invoice already at the final notice."""
    return stage not in EARLY_REMIND_STAGES or days_late >= FINAL_DAYS_LATE


def remind_gate(org: Org, actor: str, stage: int, days_late: int) -> Gate:
    """invoice_remind's default gate: none for an early reminder, else default_gate's (a bot asks a finance admin)."""
    return default_gate(org, actor, "invoice_remind") if remind_held(stage, days_late) else ALLOW


# ------------------------------------------------------------------------------------------------ payload shapes
# Each kind's payload, field by field: (name, type, words). A name ending in "?" is optional. Types: str, day
# (YYYY-MM-DD), month (YYYY-MM), int, minor (integer minor units), bool, list[...], obj, or a | b choices. What
# `actions.help` and the hub tools show; the planners accept exactly these fields.
Field = tuple[str, str, str]
_LINE = "list[{account_id?, item_id?, amount: minor, description?, tags?: obj}]"
_INVOICE_LINE = "list[{account_id?, item_id?, amount: minor, description?, tags?: obj, taxable?: bool}]"
_BILL_LINE = (
    "list[{account_id?, item_id?, po_line_id?, prepaid?: {start: month, months: int}, amount: minor, "
    "description?, tags?: obj}]"
)
_RULE: tuple[Field, ...] = (
    ("kind?", "gate|posting", "gate (before an action) or posting (on a new feed row or bill draft); default gate"),
    ("name", "str", "short name"),
    ("words?", "str", "the rule in plain words"),
    ("when", "obj", "conditions on the action's or row's facts (amount, counterparty, account, tags.*, actor...)"),
    (
        "outcome",
        "obj",
        "gate: allow|deny|needs_approval|limit; posting: {outcome: post, account_id, tags?, "
        "contact_id?, split?: [{account_id, share: basis points, tags?}]} or {outcome: ask}",
    ),
    (
        "examples",
        "list[obj]",
        "cases that must pass before the rule saves: {input, expect} (posting: expect post|ask|none, account_id?)",
    ),
    ("priority?", "int", "posting rules: lower runs first (default 100)"),
    ("external_rule_id?", "str", "the company rule this one carries out"),
    (
        "apply_from?",
        "day",
        "posting: also posts rows from that day that are still new or on the automatic Other expenses default",
    ),
)
SHAPES: dict[str, tuple[Field, ...]] = {
    "journal": (
        ("date", "day", "entry date"),
        ("memo?", "str", ""),
        (
            "lines",
            "list[{account_id, amount: minor, description?, tags?, contact_id?}]",
            "debits positive, credits negative; they sum to zero",
        ),
        ("basis?", "both|accrual", "accrual: left out of the cash P&L (depreciation, accruals)"),
        ("source?", "manual|import", "default manual"),
        ("source_id?", "str", ""),
        ("reverses?", "str", "instead of lines: the entry id to reverse (with date? and memo?)"),
    ),
    "categorize": (
        ("lines?", "list[{line_id, tags: obj}]", "tags to add or replace on posted lines"),
        ("mode?", "add|replace", "default add"),
        ("feed_id?", "str", "instead of lines: post a bank or card row to a line"),
        ("account_id?", "str", "with feed_id"),
        ("tags?", "obj", "with feed_id"),
        ("ignore?", "bool", "with feed_id: leave the row unposted"),
    ),
    "account_create": (
        ("code", "str", ""),
        ("name", "str", ""),
        ("type", "asset|liability|equity|income|expense", ""),
        ("subtype?", "str", ""),
        ("parent_id?", "str", ""),
    ),
    "account_update": (
        ("account_id", "str", ""),
        ("code?", "str", ""),
        ("name?", "str", ""),
        ("subtype?", "str", ""),
        ("parent_id?", "str", ""),
        ("active?", "bool", ""),
    ),
    "close_period": (("month", "month", ""),),
    "reopen_period": (("month", "month", ""),),
    "budget_create": (
        ("name", "str", ""),
        ("period?", "month|quarter|year|once", "default month"),
        ("account_id?", "str", ""),
        ("catch_all?", "bool", ""),
        ("team?", "str", ""),
        ("teammate?", "str", ""),
        ("vendor?", "str", ""),
        ("parent_id?", "str", ""),
        ("owner?", "str", ""),
        ("warn_pct?", "int", ""),
        ("at_limit?", "warn|ask|decline|hold_payment", ""),
        ("rollover?", "bool", ""),
        ("amount?", "minor", "none: tracked with no amount"),
        ("effective_from?", "day", ""),
    ),
    "budget_update": (
        ("budget_id", "str", ""),
        ("name?", "str", ""),
        ("owner?", "str", ""),
        ("warn_pct?", "int", ""),
        ("at_limit?", "warn|ask|decline|hold_payment", ""),
        ("rollover?", "bool", ""),
        ("active?", "bool", ""),
        ("amount?", "minor", ""),
        ("effective_from?", "day", ""),
    ),
    "allocation_set": (
        ("budget_id", "str", ""),
        ("target_kind", "card|gateway_key|teammate", ""),
        ("target_id", "str", ""),
        ("amount", "minor", ""),
    ),
    "projection_set": (
        ("account_id", "str", ""),
        ("month", "month", ""),
        ("amount", "minor", ""),
        ("team?", "str", ""),
        ("teammate?", "str", ""),
        ("method?", "trend|run_rate|recurring|fixed|manual", ""),
    ),
    "view_grant": (
        ("subject_kind", "teammate|team", ""),
        ("subject", "str", ""),
        ("what", "everything|pnl|expenses|pnl_lines|balance_sheet|bs_lines|payables|receivables|sources", ""),
        ("whose?", "own|team|company", ""),
        ("whose_team?", "str", ""),
        ("account_ids?", "list[str]", ""),
        ("new_members?", "bool", ""),
        ("expires_at?", "str", ""),
    ),
    "view_revoke": (("grant_id", "str", ""),),
    "private_lines_set": (
        ("account_id", "str", ""),
        ("private", "bool", ""),
        ("others_see?", "totals|hidden", ""),
        ("full_detail?", "list[str]", ""),
    ),
    "mirror_start": (("connection_id", "str", "the books connection to mirror"),),
    "mirror_stop": (),
    "mirror_tags": (
        ("enabled", "bool", "send tags as provider classes"),
        ("map?", "obj", "{tag kind: {tag value: provider class id}}"),
    ),
    "mirror_xero_location": (
        ("category_id", "str", "the Xero tracking category whose options are locations ('' for none)"),
    ),
    "view_defaults_set": (("manager?", "str", ""), ("member?", "str", ""), ("manager_payroll?", "totals|hidden", "")),
    "right_grant": (
        ("teammate", "str", ""),
        ("right", "str", "finance.book|ap|ar|pay|cards|budgets|rules|admin|attribution"),
        ("expires_at?", "str", ""),
    ),
    "right_revoke": (("teammate", "str", ""), ("right", "str", "")),
    "reconcile": (
        ("money_account_id", "str", ""),
        ("statement_end", "day", "the statement's last day"),
        (
            "statement_balance?",
            "minor",
            "the bank's ending balance in cents: typed when no bank statement ends on statement_end",
        ),
        ("cleared?", "list[str]", "feed row ids; default: every settled row through that day not yet cleared"),
        ("opening_balance?", "minor", ""),
    ),
    "reconcile_undo": (("reconciliation_id", "str", ""),),
    "connection_create": (
        ("provider", "mercury|stripe|brex", ""),
        ("credential_id", "str", ""),
        ("name?", "str", ""),
        ("probe", "obj", "the provider read; POST /api/v2/finance/connections makes it: use that route"),
        ("approver_email?", "str", ""),
        ("token_creator_email?", "str", ""),
        ("server_ip?", "str", ""),
        ("history_from?", "str", "the first day of its history, YYYY-MM-DD; default Jan 1"),
        ("transfer_account_id?", "str", "Stripe"),
        ("capital_account_id?", "str", "Stripe"),
    ),
    "connection_sync": (("connection_id", "str", ""),),
    "connection_disconnect": (("connection_id", "str", ""),),
    "books_disconnect": (("connection_id", "str", ""),),
    "bills_address_set": (("address", "str", "the bills address, or empty to clear it"),),
    "finance_approver_set": (("approver", "str", "a person, or empty for the owner"),),
    "connection_map": (("money_account_id", "str", ""), ("account_id", "str", "")),
    "connection_settings": (
        ("connection_id", "str", ""),
        ("card_user_id?", "str", "the Mercury user cards are issued to when a card names none (empty clears it)"),
        ("transfer_account_id?", "str", "Stripe: Connect transfers' expense line"),
        ("capital_account_id?", "str", "Stripe: Capital loan line"),
    ),
    "payment_settings": (
        ("direct_send?", "bool", ""),
        ("cash_below?", "minor", "finance.cash.below fires when cash drops under this; 0 turns it off"),
    ),
    "card_create": (
        ("holder", "str", ""),
        ("budget_id", "str", ""),
        ("amount", "minor", "monthly limit"),
        (
            "kind?",
            "standing|person",
            "standing for a bot (the default for one), person for a teammate; single_use is not on Mercury yet",
        ),
        ("nickname?", "str", ""),
        ("money_account_id?", "str", ""),
        ("merchant?", "str", "the merchant it is for: recorded, not enforced (Mercury has no merchant locks)"),
        (
            "provider_user_id?",
            "str",
            "the Mercury user the card is issued to; left out, Tico uses the "
            "holder's Mercury user (same email) or the connection's card user",
        ),
    ),
    "card_update_limit": (("card_id", "str", ""), ("amount", "minor", "")),
    "card_freeze": (("card_id", "str", ""), ("budget_id?", "str", ""), ("reason?", "str", "")),
    "card_unfreeze": (("card_id", "str", ""), ("reason?", "str", "")),
    "card_cancel": (("card_id", "str", ""), ("reason?", "str", "")),
    "card_resolve": (("card_id", "str", ""), ("provider_card_id?", "str", ""), ("none?", "bool", "")),
    "card_save": (("card_id", "str", ""), ("vendor", "str", "a vendor contact's id, or the name the vendor goes by")),
    "card_unsave": (("card_id", "str", ""), ("vendor", "str", "the vendor the card was saved on")),
    "recipient_add": (
        ("name", "str", ""),
        ("method", "ach|wire|check", ""),
        ("account_type?", "str", ""),
        (
            "address",
            "obj",
            "the payee's address in Mercury's keys (every method needs one): address1, "
            "city, region, postalCode, country; address2 is optional",
        ),
        ("email?", "str", ""),
        ("contact_id?", "str", ""),
        ("replaces?", "str", ""),
        ("money_account_id?", "str", ""),
        ("account_number?", "str", "ach or wire: the account number, digits; sealed, never stored readable"),
        ("routing_number?", "str", "ach or wire: the 9-digit routing number; sealed, never stored readable"),
    ),
    "payment_create": (
        ("recipient_id", "str", "the payee (required unless method is internal)"),
        ("amount", "minor", ""),
        ("money_account_id?", "str", "the bank to pay from"),
        ("memo?", "str", ""),
        ("obligation?", "str", "one live payment per obligation (bill:<id>)"),
        ("account_id", "str", "the line it posts to (required unless method is internal)"),
        ("tags?", "obj", ""),
        ("mode?", "approval_queue|direct", "default approval_queue"),
        ("purpose?", "obj", ""),
        ("method?", "internal", "a move between our own bank accounts: from_account and to_account"),
        ("from_account?", "str", "internal only: the bank account to take from"),
        ("to_account?", "str", "internal only: the bank account to move it into, same connection"),
    ),
    "payment_cancel": (
        ("payment_id?", "str", ""),
        ("transfer_id?", "str", "an internal transfer not yet sent (instead of payment_id)"),
    ),
    "rule_create": _RULE,
    "rule_update": (
        ("rule_id", "str", ""),
        *((n if n.endswith("?") else n + "?", t, w) for n, t, w in _RULE if n != "kind?"),
    ),
    "rule_enable": (("rule_id", "str", ""),),
    "rule_disable": (("rule_id", "str", ""),),
    "rule_test": (
        ("rule_id?", "str", "an existing rule"),
        ("when?", "obj", "or a draft's conditions"),
        ("outcome?", "obj", ""),
        ("kind?", "gate|posting", "a draft's kind; default gate"),
    ),
    "contact_create": (
        ("name", "str", ""),
        ("kind", "vendor|customer|both", ""),
        ("emails?", "list[str]", ""),
        ("default_account_id?", "str", "the line a vendor's bills and rows default to"),
        ("is_1099?", "bool", ""),
        ("tax_id?", "str", "sealed; only its last 4 show, to finance admins"),
        ("recipient_id?", "str", "the payment details bills to this vendor are paid to"),
        ("seats?", "int", "vendors: seats or licenses"),
        ("renewal_on?", "day", "vendors: the next renewal date"),
    ),
    "contact_update": (
        ("contact_id", "str", ""),
        ("name?", "str", ""),
        ("kind?", "vendor|customer|both", ""),
        ("emails?", "list[str]", ""),
        ("default_account_id?", "str", ""),
        ("is_1099?", "bool", ""),
        ("tax_id?", "str", ""),
        ("recipient_id?", "str", ""),
        ("active?", "bool", ""),
        ("seats?", "int", "vendors"),
        ("renewal_on?", "day", "vendors: a day, or empty to clear"),
    ),
    "bill_create": (
        ("vendor_id", "str", "a vendor contact"),
        ("number?", "str", "the vendor's bill number"),
        ("bill_date", "day", ""),
        ("due_date?", "day", "or terms_days"),
        ("terms_days?", "int", "due this many days after bill_date"),
        ("memo?", "str", ""),
        (
            "lines",
            _BILL_LINE,
            "expense lines; amounts positive; po_line_id bills an open purchase "
            "order's line; prepaid spreads a line over months from its start",
        ),
        ("attachments?", "list[str]", "Library file ids"),
        ("origin?", "manual|email|upload", ""),
    ),
    "bill_update": (
        ("bill_id", "str", ""),
        ("vendor_id?", "str", "draft only"),
        ("number?", "str", ""),
        ("bill_date?", "day", "draft only"),
        ("due_date?", "day", ""),
        ("terms_days?", "int", ""),
        ("memo?", "str", ""),
        ("lines?", _BILL_LINE, "draft only; replaces every line"),
        ("attachments?", "list[str]", "file ids to add"),
    ),
    "bill_approve": (("bill_id", "str", "enters a draft: expense lines debit, accounts payable credit"),),
    "bill_schedule": (
        ("bill_id", "str", ""),
        ("pay_on", "day", "the payment is requested on this day"),
        ("money_account_id", "str", "the bank account it is paid from"),
        ("recipient_id?", "str", "default: the vendor's"),
        ("memo?", "str", ""),
    ),
    "bill_mark_paid": (
        ("bill_id", "str", ""),
        ("amount?", "minor", "default: what is left"),
        ("date?", "day", "default today"),
        ("feed_id?", "str", "the bank or card row that paid it (links it, never posts expense)"),
        ("money_account_id?", "str", "or the money account it was paid from (its bank row links later)"),
        ("account_id?", "str", "or another money line; none: a clearing account"),
    ),
    "bill_unschedule": (("bill_id", "str", ""), ("reason?", "str", "")),
    "bill_void": (("bill_id", "str", ""), ("reason?", "str", "")),
    "prepaid_amortize": (("bill_line_id", "str", ""), ("month", "str", "YYYY-MM, due and not yet expensed")),
    "attribute": (
        ("line_id", "str", "a posted P&L line"),
        (
            "splits",
            "list[{teammate?: str, team?: str, share_bps: int}]",
            "shares in basis points (1 to 10000, total at most 10000; the rest stays unattributed); [] clears "
            "the override, so the line counts as its rule or tags again",
        ),
    ),
    "attribute_undo": (("line_id", "str", "the attribution before the latest change on the line is put back"),),
    "attribution_rule_set": (
        ("id?", "str", "update this rule; omit to create one"),
        ("name", "str", ""),
        (
            "match",
            "{kind: vendor|account|money_account|class|location|project, id: str}",
            "vendor: a vendor's contact id; account: a P&L account; money_account: the bank or card account "
            "a line was paid with; class, location, project: the record a mirrored line's tag holds",
        ),
        ("splits", "list[{teammate?: str, team?: str, share_bps: int}]", "as on attribute, at least one"),
        ("enabled?", "bool", "default true"),
        (
            "apply_from?",
            "day",
            "also re-applies the rule to lines from that day that have no person's or bot's override",
        ),
    ),
    "attribution_rule_delete": (("id", "str", "lines it attributed go back to their tags; overrides stay"),),
    "attribution_map": (
        (
            "items",
            "list[{kind: class|location|project, id: str, team?: str, teammate?: str}]",
            "one rule per dimension: its lines go to the team and/or teammate (100%) from the earliest line on; "
            "neither clears the dimension's rule",
        ),
    ),
    "campaign_owner_set": (
        ("campaign_id", "str", "a campaign the ad spend import reads"),
        ("team?", "str", "the team its spend counts for"),
        ("teammate?", "str", "or the teammate (a bot or a person); neither: back to the account's bot"),
    ),
    "campaign_owner_undo": (("campaign_id", "str", "the owner before the latest change is put back"),),
    "receipt_read": (
        ("receipt_id", "str", "a receipt the asker may see"),
        ("amount", "minor", "the total on the receipt"),
        ("date", "day", "the date on the receipt"),
        ("vendor?", "str", "the vendor as the receipt names it"),
    ),
    "receipt_match": (
        ("receipt_id", "str", "the receipt to decide"),
        ("decision", "accept | reject", "accept attaches the file to the suggested row; reject refuses the suggestion"),
        ("feed_id?", "str", "or another bank or card row to attach it to (accept)"),
    ),
    "receipt_match_undo": (("receipt_id", "str", "the receipt whose latest accept is put back"),),
    "subscription_confirm": (
        ("subscription_id", "str", "a subscription the daily look suggested, or one already confirmed"),
        ("status", "active|ignored|cancelled", "active: it is one; ignored: it is not; cancelled: it has ended"),
        ("amount?", "minor", "the expected amount each charge is judged against (a price rise shows as a finding)"),
        ("cadence?", "monthly|annual", "how often it is charged"),
        ("seats?", "int", "how many seats it covers (null: none)"),
    ),
    "subscription_undo": (("subscription_id", "str", "the fields before the latest confirmation are put back"),),
    "vendor_merge": (
        ("into", "str", "the vendor contact the others become"),
        ("merge", "list[str]", "vendor names (as a bank row reads them) or vendor contact ids to fold into it"),
    ),
    "vendor_unmerge": (
        ("into", "str", "the vendor the merge made"),
        ("keys", "list[str]", "the keys a merge returned"),
    ),
    "gateway_topup": (
        ("money_account_id", "str", "a bank money account the money comes from"),
        ("amount", "minor", "more than zero: the money moved onto Agent Tools credit"),
        ("date?", "day", "default today"),
        ("memo?", "str", "up to 140 characters"),
    ),
    "invoice_create": (
        ("customer_id", "str", "a customer contact"),
        ("number?", "str", ""),
        ("invoice_date", "day", ""),
        ("due_date?", "day", "or terms_days"),
        ("terms_days?", "int", ""),
        ("memo?", "str", ""),
        (
            "lines",
            _INVOICE_LINE,
            "income lines; amounts positive; taxable defaults to true on income "
            "lines of an invoice with a sales tax line",
        ),
        ("payment_link?", "str", ""),
    ),
    "invoice_send": (
        (
            "invoice_id",
            "str",
            "posts accounts receivable debit, income credit; with an email on file and a "
            "Finance Owner mailbox, returns the email's text under a send approval",
        ),
    ),
    "invoice_remind": (
        ("invoice_id", "str", "an unpaid sent invoice"),
        (
            "stage",
            "int",
            "days past its due date: 1, 7, 30, 60 or 90; each stage is reminded once, and only "
            "once the invoice is that late; needs a Finance Owner mailbox and an email on "
            "file",
        ),
    ),
    "invoice_delivery": (
        ("invoice_id", "str", "the invoice whose email the Finance Owner sent or tried to"),
        ("stage?", "int", "a reminder's stage (1, 7, 30, 60 or 90); left out for the invoice's own email"),
        ("delivered", "bool", "true when the email went out; false with a reason when it did not"),
        ("reason?", "str", "why it did not go (required when delivered is false)"),
    ),
    "invoice_record_payment": (
        ("invoice_id", "str", ""),
        ("amount", "minor", "may be part of what is owed"),
        ("date?", "day", ""),
        ("feed_id?", "str", "the bank row it came in on"),
        ("money_account_id?", "str", "or the money account it went to (its row links later)"),
        ("account_id?", "str", "or another money line; none: a clearing account"),
    ),
    "invoice_write_off": (
        ("invoice_id", "str", ""),
        ("amount?", "minor", "default: what is left"),
        ("account_id?", "str", "default: Other expenses"),
        ("date?", "day", ""),
        ("memo?", "str", ""),
    ),
    "invoice_void": (("invoice_id", "str", ""), ("reason?", "str", "")),
    "attach": (
        ("subject_kind", "entry|feed|bill|invoice|unmatched", "unmatched: receipts waiting for a match"),
        ("subject_id?", "str", "not for unmatched"),
        ("file_ids", "list[str]", "Library file ids (a receipt, a bill's PDF)"),
    ),
    "feed_match": (
        ("feed_id", "str", "a settled bank row not yet in the books"),
        (
            "settlement_ids",
            "list[str]",
            "the waiting marked-paid payments it pays (its expected list); their amounts add up to the row's",
        ),
    ),
    "tax_jurisdiction_add": (
        ("code", "str", "a short code, such as US-CA"),
        ("name", "str", "the jurisdiction's name"),
        ("authority_id?", "str", "a vendor contact its remittances are paid to"),
        ("due_day?", "int", "the day of the month after each quarter its return falls due, 1 to 28"),
    ),
    "tax_remit": (
        ("jurisdiction", "str", "the code of a sales tax jurisdiction"),
        ("period", "str", "a quarter, like 2026-Q3"),
        ("amount?", "minor", "default: what the quarter still owes"),
        ("bill_date?", "day", "default today"),
        ("due_date?", "day", "the bill's due date"),
        ("number?", "str", "the authority's reference"),
    ),
    "import_raw_totals": (
        ("csv", "str", "a CSV with a header: month (YYYY-MM), line, amount (whole cents), and optionally team"),
        ("basis", "cash|accrual", "the basis the figures were reported on"),
        ("mapping", "obj", "each sheet line name to an account id or code"),
        ("source_name?", "str", "what the file was called, for the record"),
    ),
    "item_create": (
        ("name", "str", ""),
        ("kind", "service|inventory|non_inventory|bundle|category|raw_material|assembly", ""),
        ("sku?", "str", ""),
        ("unit?", "str", ""),
        ("price?", "minor", "in the book's currency"),
        ("income_account_id?", "str", "the account a sale of it posts to"),
        ("expense_account_id?", "str", "the account a purchase of it posts to"),
        ("asset_account_id?", "str", "inventory it holds"),
    ),
    "item_update": (
        ("item_id", "str", ""),
        ("name?", "str", ""),
        ("kind?", "service|inventory|non_inventory|bundle|category|raw_material|assembly", ""),
        ("sku?", "str", ""),
        ("unit?", "str", ""),
        ("price?", "minor", "a change asks for approval"),
        ("income_account_id?", "str", ""),
        ("expense_account_id?", "str", ""),
        ("asset_account_id?", "str", ""),
        ("active?", "bool", ""),
    ),
    "location_create": (
        ("name", "str", ""),
        ("kind?", "store|office|warehouse|plant|customer_site|vehicle|other", ""),
        ("in_books?", "bool", "a mirrored book: false keeps it in Tico; customer sites and vehicles default to false"),
        ("parent_id?", "str", "the location it sits under"),
        ("address?", "obj", "up to 10 text fields"),
    ),
    "location_update": (
        ("location_id", "str", ""),
        ("name?", "str", ""),
        ("kind?", "store|office|warehouse|plant|customer_site|vehicle|other", ""),
        ("parent_id?", "str", "empty to clear"),
        ("address?", "obj", ""),
        ("active?", "bool", ""),
    ),
    "project_create": (
        ("name", "str", ""),
        ("customer_id?", "str", "a customer contact"),
        ("status?", "open|closed", ""),
    ),
    "project_update": (
        ("project_id", "str", ""),
        ("name?", "str", ""),
        ("customer_id?", "str", "empty to clear"),
        ("status?", "open|closed", ""),
        ("active?", "bool", ""),
    ),
    "po_create": (
        ("vendor_id", "str", "a vendor contact"),
        ("number?", "str", "default PO-0001 onward"),
        ("po_date", "day", ""),
        ("memo?", "str", ""),
        ("lines", _LINE, "expense lines; amounts positive"),
    ),
    "po_send": (("po_id", "str", "a draft is marked sent; nothing is emailed"),),
    "po_approve": (("po_id", "str", "holds each line's unbilled amount in its budget; over $1,000 asks the owner"),),
    "po_close": (("po_id", "str", "an approved order closes; what is not billed is released"),),
    "po_void": (("po_id", "str", "a draft, sent or approved order nothing is billed against"),),
    "estimate_create": (
        ("customer_id", "str", "a customer contact"),
        ("number?", "str", "default EST-0001 onward"),
        ("estimate_date", "day", ""),
        ("memo?", "str", ""),
        ("lines", _LINE, "income lines; amounts positive"),
    ),
    "estimate_send": (("estimate_id", "str", "a draft is marked sent; the owner approves it"),),
    "estimate_accept": (("estimate_id", "str", "a sent estimate is accepted"),),
    "estimate_decline": (("estimate_id", "str", "a sent estimate is declined"),),
    "estimate_convert": (("estimate_id", "str", "an accepted estimate becomes one invoice draft, once"),),
    "statement_post": (
        ("money_account_id", "str", ""),
        ("file", "str", "the statement file, base64: CSV, OFX or QFX, 25 MB at most"),
        ("file_name?", "str", "what the file was called, for the record"),
        ("preview_token?", "str", "from the preview of this file: post only what it showed"),
        ("skip?", "list[str]", "row ids (the preview's row id) to leave out of the post"),
        ("signs?", "auto|as_shown|flipped", "how the amounts read; the same as the preview (default auto)"),
    ),
    "statement_undo": (("upload_id", "str", "a statement upload with no reconciled row"),),
    "money_account_add": (
        ("kind", "bank|card_program", ""),
        ("name", "str", "e.g. Chase Checking"),
        ("last4?", "str", "the account number's last 4 digits"),
        ("subtype?", "checking|savings|credit|debit", "checking for a bank, credit for a card by default"),
        ("account_id?", "str", "an existing line to map it to; default a new line"),
    ),
}
WORDS: dict[str, str] = {
    "journal": "Post a balanced entry, or reverse one.",
    "categorize": "Tag posted lines, or post (or ignore) a bank or card row.",
    "account_create": "Add a line to the chart of accounts.",
    "account_update": "Rename, move or retire a line.",
    "close_period": "Close a month so nothing posts into it.",
    "reopen_period": "Reopen a closed month.",
    "budget_create": "Make a budget.",
    "budget_update": "Change a budget (a new version from a date).",
    "allocation_set": "Give a teammate, team or card part of a budget.",
    "projection_set": "Set a line's projection for a month.",
    "view_grant": "Let a teammate or team see more of Finance.",
    "view_revoke": "Take a view grant back.",
    "private_lines_set": "Make a line private (payroll) and say who sees its detail.",
    "view_defaults_set": "Set what managers and members see by default.",
    "mirror_start": "Switch the books to a provider's books (preview first).",
    "mirror_stop": "Switch a mirrored book back to native.",
    "mirror_tags": "Send tags to the provider as its classes (off by default).",
    "mirror_xero_location": "Pick the Xero tracking category that holds locations (the other is classes).",
    "right_grant": "Give a teammate a Finance right.",
    "right_revoke": "Take a Finance right back.",
    "reconcile": "Match a statement to the feed and lock it.",
    "reconcile_undo": "Unlock a reconciliation.",
    "connection_create": "Connect a bank or Stripe.",
    "connection_sync": "Sync a connection now.",
    "connection_disconnect": "Disconnect a provider.",
    "connection_map": "Point a money account at a line.",
    "books_disconnect": "Disconnect a books connection (its HQ grant is revoked first).",
    "bills_address_set": "Set or clear the address vendors send bills to (empty clears it).",
    "finance_approver_set": "Name the one person who approves finance-admin actions (empty returns them to the owner).",
    "connection_settings": "Set a connection's card user (Mercury) or lines (Stripe).",
    "payment_settings": "Turn direct send on or off and set the cash alert.",
    "card_create": "Issue a card on a budget.",
    "card_update_limit": "Change a card's limit.",
    "card_freeze": "Freeze a card.",
    "card_unfreeze": "Unfreeze a card.",
    "card_cancel": "Cancel a card.",
    "card_resolve": "Say whether the bank issued a card whose creation was cut off.",
    "card_save": "Record that a card is saved on a vendor's account, so a bot can buy there with it.",
    "card_unsave": "Record that a card was removed from a vendor's account.",
    "recipient_add": "Add someone to pay (bank details are sealed).",
    "payment_create": "Request a payment, or move money between two of our bank accounts (method internal).",
    "payment_cancel": "Cancel a queued payment, or an internal transfer not yet sent.",
    "rule_create": "Add a gate or posting rule; its examples must pass.",
    "rule_update": "Change a rule.",
    "rule_enable": "Turn a rule on.",
    "rule_disable": "Turn a rule off.",
    "rule_test": "Run a rule over the last 90 days you can see; writes nothing.",
    "contact_create": "Add a vendor or customer.",
    "contact_update": "Change a vendor or customer.",
    "bill_create": "Record a bill as a draft (its lines hold budget).",
    "bill_update": "Change a bill (lines only while it is a draft).",
    "bill_approve": "Enter a draft bill: it posts to payables and its budget hold becomes spend.",
    "bill_schedule": "Pay a bill on a day: a payment is requested then.",
    "bill_unschedule": "Take a bill off its schedule: it stays open and unpaid.",
    "bill_mark_paid": "Record that a bill was paid, from a bank or card row, a money account or line.",
    "bill_void": "Void a bill (an entered one is reversed).",
    "prepaid_amortize": "Expense one due month of a prepaid bill line, out of its prepaid asset.",
    "gateway_topup": "Top up Agent Tools credit from a bank account: a prepaid asset moves, no expense.",
    "attribute": "Set who a posted P&L line counts for, in shares (teammates and teams); [] clears it.",
    "attribute_undo": "Put back the attribution a line had before its latest change.",
    "attribution_rule_set": "Create or change a rule that attributes lines by vendor, account or money account.",
    "attribution_rule_delete": "Delete a rule: its lines go back to their tags (overrides stay).",
    "attribution_map": "Map classes, departments or projects to teams or teammates, one rule each.",
    "campaign_owner_set": "Give an ad campaign's spend to a teammate or team (neither: the account's bot).",
    "campaign_owner_undo": "Put back the owner an ad campaign had before its latest change.",
    "receipt_read": "Set a receipt's amount, date and vendor as read from its file.",
    "receipt_match": "Accept a receipt's suggested bank or card row (attaches the file), or refuse the suggestion.",
    "receipt_match_undo": "Put back a receipt's match: detach the file and restore the suggestion it had.",
    "subscription_confirm": "Confirm a recurring charge as a subscription, ignore it, or mark it cancelled.",
    "subscription_undo": "Put back a subscription's fields from before its latest confirmation.",
    "vendor_merge": "Fold names and vendor contacts into one vendor: their rows, bills and budgets count as it.",
    "vendor_unmerge": "Undo a vendor merge: each name goes back where it was, and archived contacts come back.",
    "invoice_create": "Draft an invoice.",
    "invoice_send": "Send an invoice: it posts to receivables, and returns its email (text, recipients, send approval).",
    "invoice_remind": (
        "Remind the customer an unpaid invoice is late (once per stage), by email: the 1, 7 and 30 day stages under the "
        "sending policy, the 60 and 90 day ones under a send approval."
    ),
    "invoice_delivery": "Report whether the Finance Owner's invoice email went out: delivered, or why it did not.",
    "invoice_record_payment": "Record money received on an invoice (part or all).",
    "invoice_write_off": "Write off what a customer will not pay.",
    "invoice_void": "Void an invoice.",
    "attach": "Attach receipts or documents to an entry, a bank or card row, a bill or an invoice.",
    "feed_match": "Link a bank row to the payments marked paid it is the bank side of (the bank moves once).",
    "tax_jurisdiction_add": "Add a sales tax jurisdiction: its liability account and quarterly due date.",
    "tax_remit": "Remit a quarter's sales tax: a bill to the tax authority, tagged with the quarter.",
    "import_raw_totals": "Import a spreadsheet's history as raw totals: one balanced entry per month.",
    "item_create": "Add a product or service that lines and documents name.",
    "item_update": "Rename, re-account, deactivate, or change the price of an item (a price change asks first).",
    "location_create": "Add a location that lines can be tagged with.",
    "location_update": "Rename, move, or deactivate a location.",
    "project_create": "Add a project that lines can be tagged with.",
    "project_update": "Rename, re-status, or deactivate a project.",
    "po_create": "Draft a purchase order: its lines are what the vendor will bill.",
    "po_send": "Mark a draft purchase order sent.",
    "po_approve": "Approve an order: each line's unbilled amount holds budget until it is billed or closed.",
    "po_close": "Close an approved order: what is not billed is released.",
    "po_void": "Void an order nothing has been billed against.",
    "estimate_create": "Draft an estimate for a customer.",
    "estimate_send": "Mark an estimate sent (the owner approves).",
    "estimate_accept": "Record that the customer accepted an estimate.",
    "estimate_decline": "Record that the customer declined an estimate.",
    "estimate_convert": "Make an accepted estimate one invoice draft (once).",
    "statement_post": "Post a bank or card statement file: its new rows enter the feed and post by the usual rules.",
    "statement_undo": "Undo a statement upload: its rows leave the feed, unless a reconciliation has cleared one.",
    "money_account_add": "Add a bank account or card Tico cannot connect, for statement uploads.",
}


def fields(kind: str) -> tuple[str, ...]:
    """The field names a kind's payload accepts."""
    return tuple(name.rstrip("?") for name, _, _ in SHAPES.get(kind, ()))
