# Finance tools

Seven hub tools reach Finance. Each is an MCP tool (`tico_finance_*`) and a `tico finance` command with the same
inputs. Every call runs as its caller, a person or a bot, with that caller's own Finance rights and view: a bot
without finance.pay cannot pay, and a bot sees only what its view covers. Payroll's private lines stay private for
everyone. The tools call the Finance API under `/api/v2/finance/`; nothing else reads or writes the books.

## The tools

| Tool | Command | Input | Output |
|---|---|---|---|
| `tico_finance_search` | `tico finance search` | `kind` (entry, feed, bill, invoice, contact, rule, card, account, item, project, vendor, campaign, subscription, receipt; leave it out to search all but account, vendor, campaign, subscription and receipt), `q`, filters (`status`, `contact_id`, `vendor`, `account_id`, `money_account_id`, `start`, `end`, `aging`, `contact_kind`, `active`, `rule_kind`, `month` for campaigns, `status` for receipts), `cursor`, `limit` (up to 200) | `{results, next_cursor, view_version}` |
| `tico_finance_report` | `tico finance report <kind>` | `kind` (pnl, balance_sheet, cash_flow, budget_vs_actual, ap_aging, ar_aging, spend_by, campaigns, subscriptions, close, sales_tax, 1099), `start`, `end`, `period`, `basis`, `compare`, `top_n`, `by`; `month` for close; `year` for sales_tax and 1099 | the report, rows past `top_n` folded into "Other · n"; sales_tax and 1099 are whole or an error, and only for someone who sees everything |
| `tico_finance_metric` | `tico finance metric <name>` | `name` (cash, burn, runway_months, revenue, spend, budget_remaining, budget_pct_used, ap_due, ar_overdue, uncategorized_count, unreconciled_days, unattributed, ad_spend, per_conversion, subscriptions_monthly) and its filters | `{value, as_of, ...}`; the budget metrics add `pace_month_end`, `spent_from` (books, platform or mixed: an ad budget reads its platform's daily spend in each month a healthy import covers, in place of that platform's charges), `platform` and `platform_as_of` |
| `tico_finance_brief` | `tico finance brief` | none | `{lines, as_of, changed_since, version}`: a few short lines about the money you may see (your budgets, your team's, cash and burn where you see the company, Watch findings, unattributed spend); `as_of` is when those numbers last moved (backend/modules/finance/finance/brief.py) |
| `tico_finance_act` | `tico finance act <kind>` | `kind`, `payload` (JSON), `dry_run`, `operation_id` | `{status, action_id, code, reason, result?, impact?}` |
| `tico_finance_action` | `tico finance action <id>` | `action_id` | the action's current status |
| `tico_finance_inbox` | `tico finance inbox` | `kind`, `cursor`, `limit` | `{items, counts, next_cursor}`: the caller's Finance work queue; with `kind`, that kind alone, paged past its first 200 |

The Finance transactions list (its feed read) leaves out an `ignored` row that the bank has ended: its `provider_status`
is then Mercury's own word, `cancelled`, `failed`, `blocked` or `reversed` (the list shows `cancelled` as "canceled" and
`reversed` as "returned"). Setting `status` to `failed` lists those alone. A row the bank voids or reverses after a finished
reconciliation cleared it keeps its booked status: it stays in the list, does not appear under `failed`, and its
`provider_status` holds the bank's word. A row a person ignored stays in the list as `ignored` until the bank ends it; then
it leaves the list like any other row the bank ended.

## Vendors

A bank or card row's vendor is one identity per merchant. Its key strips what the bank adds to a name: a processor
prefix (`SQ *`, `TST*`, `PAYPAL *`), a reference or store number and case, so `GOOGLE *ADS8812` and `GOOGLE ADS` are one
vendor. The Transactions read (and `tico_finance_search` on `feed`) gives each bank or card row `vendor: {id, name}`: `id` is
the contact the key resolves to, else the key, and `name` is the contact's name. Watch's duplicate charge and price
increase checks group by that vendor and name the finding by it.

Who sees a vendor is one rule (`backend/modules/finance/finance/visible.py`, "Who sees what"). Totals add only the lines in the reader's
view. A total that lost a hidden (private) line is marked `excl: true`, so nobody can subtract a private line out. A
vendor's name and aliases show when the reader sees one of its lines in the period, or when the reader sees every contact
(the payables view, or full detail), or when a vendor attribution rule names them or someone they manage. A vendor whose
only lines are private never shows its name to a reader without full detail. So a spending bot sees the vendors it pays,
with only its own spend. `tico_finance_search` `kind: vendor` returns `{id, name, aliases, month: {spend, excl, as_of}}`
for each vendor whose name shows (this month's spend by default), and leaves the rest out.

`GET /api/v2/finance/unattributed` (and the `unattributed` metric: `{amount, lines, excl}`) is the Unattributed queue: P&L
lines in the period with no team, teammate or attribution in force, the reader's slice only.

Campaigns (`GET /api/v2/finance/campaigns?month=YYYY-MM`, `tico_finance_search` `kind: campaign`, the `campaigns` report and the
`ad_spend` and `per_conversion` metrics) are the ad campaigns an ad account reports. Each has an owner: a team or a teammate
set by the `campaign_owner_set` action (`campaign_id`, plus `team` or `teammate`; neither returns it to the account's
owner), undone by `campaign_owner_undo`. With no owner set it is the account's bot (`inherited: true`). A campaign's
platform charges are split across owners by their campaigns' spend (`platform_share.py`), and budgets count it for the
owner. A reader sees a campaign when they see everything, own it, manage its owner, or see a charge attributed through it;
zero-spend campaigns follow the same rule. Clicks and conversions come from the platform: Google Ads' conversions, and
Meta's `conversions` (or its `actions`) summed over the offsite and onsite conversion action types. `per_conversion` is
the spend over the conversions in cents, null when there are none.

Receipts (`GET /api/v2/finance/receipts?status=`, `tico_finance_search` `kind: receipt`) are Library files filed to Finance as receipts. Tico reads a receipt's amount, date and vendor from the file's indexed text (text, Markdown, HTML and CSV files; a PDF or an image has none until someone sets it with `receipt_read`), with no model call. A read receipt is suggested on the bank or card row it matches: the same amount (or a total with a tip of up to 30%), the same merchant, and a date within five days. A row never holds two suggestions. `receipt_match` accepts (attaching the file to the row) or refuses a suggestion, and `receipt_match_undo` puts an accept back. Auto-attach is off unless the book sets `receipt_auto_attach_at`. The briefing's "Needs you" line counts the card charges with no receipt and the matches to check. Tico never writes receipts to QuickBooks or Xero.

Subscriptions (`GET /api/v2/finance/subscriptions?status=`, `tico_finance_search` `kind: subscription`, the `subscriptions` report and the `subscriptions_monthly` metric) are the recurring charges a book pays: one row per vendor paid from one card or money account. The daily look (`subscriptions.detect`, run once a day from Finance upkeep) suggests a monthly one when the vendor charged in each of the three calendar months before this one, at amounts within 25% of each other and on the same day of the month within 5 days, and an annual one when two charges are 11 to 13 months apart. It posts nothing to QuickBooks or Xero. A person with finance.book, the Finance Owner included, confirms it with `subscription_confirm` (`subscription_id`, `status` active, ignored or cancelled, and optionally `amount`, `cadence`, `seats`); `subscription_undo` puts back the fields from before the latest confirmation. An active subscription's charge at least 10% above its expected amount is a price increase in Watch, and an active subscription on an idle bot's card is unused, as any monthly charge is. An ignored subscription raises no Watch finding and is never suggested again; a cancelled one's charges keep Watch's usual checks. A suggested or active subscription with no charge for two periods past its next charge is cancelled by the look, and one the look cancelled is suggested again when the vendor charges again. A reader sees a subscription when they see everything, own its attribution (or manage an owner), or see its latest charge's line. `monthly` is an annual amount over twelve.

`vendor_merge {into, merge}` folds names and vendor contacts into `into` (a vendor). `merge` takes name keys (as a row reads
them) or contact ids; every name a merged contact went by moves to `into`, and a native book archives the merged contact.
Spend by vendor, budgets and attribution rules then count the names as `into`. A name already on another contact is
refused, and the error says which. `vendor_unmerge {into, keys}` takes back a merge: pass the `keys` it returned. A mirrored
book (QuickBooks, Xero) gets only the aliases; its contacts are left alone.

## Classes, departments and projects

A QuickBooks or Xero book tags its lines with the class, department (location) and project (job) the provider holds.
Attribution rules match those tags too: `attribution_rule_set` takes `match` kind `class`, `location` or `project` with
the record's id. `attribution_map {items: [{kind, id, team?, teammate?}]}` sets one rule per class, department or
project at 100% to the team or teammate, from the earliest line that carries it, so the lines already posted re-roll. An
item with neither `team` nor `teammate` clears its rule. `GET /api/v2/finance/attribution/dimensions` lists them, largest
amount first, over the last 12 months. Precedence for a line: a person's or bot's override, then a vendor rule, a
money-account rule, an account rule, a class rule, a department rule, a project rule, then the line's own tags. Tico
never writes these to the provider: they are Tico-side, and no outbox row is made.

A book with no bank connection works the same: Watch reads its posted expense entries as the charges for any money
account that has no feed rows in the window, one charge per entry, grouped by its vendor. A book with feed rows reads
those rows, as before.

## Acting

`tico finance act help` lists every action kind with the right it needs; `tico finance act help --payload
'{"kind":"bill_create"}'` gives one kind's fields. An action is committed, sent for approval (`needs_approval`),
`denied` or `failed`, with a reason in words.

`operation_id` is the action's key, so a retry never acts twice. Use one made from what you act on, for example
`categorize:<feed id>`. A call with a key Finance has seen returns only that action's id and status, read fresh, never
the first call's result. A denied or failed key stays that way; a new attempt needs a new key. `--dry-run` says what
would happen and changes nothing; it needs no key.

A vendor takes `seats` (a whole number) and `renewal_on` (`YYYY-MM-DD`; empty clears it) on `contact_update`. Its renewal date raises `finance.vendor.renewal_due` 30 and 7 days before it, once per date and stage. Customers refuse both.

An internal transfer is `payment_create` with `method: "internal"`, `from_account` and `to_account` (the company's own bank accounts on one Mercury connection) and `amount` (cents), with an optional `memo`. The requester must see both accounts; otherwise the action is denied and the refusal names neither account. It takes the payment gates: over $1,000 asks the owner (§6.4 rule 2), and a company rule can ask for more. Rules on `accounts` match a transfer by its two ledger accounts. The new-recipient rule never applies, since an own account is never a new recipient. There is no budget hold: a move between our accounts is not an expense. Right before Mercury is called, the send re-checks the requester's payment right and view, the payments switch for the connection, and the gates (with their counters); a rule that now denies cancels the transfer, and one that now asks holds it until approved. Until its call is claimed, a queued transfer can be canceled with `payment_cancel` and `{"transfer_id": ...}`; once it is claimed or sent, cancel is refused and the transfer is checked in Mercury. Mercury gets it once, under its own key (POST /transfer). An unknown result is never sent again: it is looked for by its key (in the note) in Mercury's transactions, and that transaction's created time is its submit day until then the claim time stands. A refused result is not sent again either, and a finance admin is asked to check Mercury. Both legs post as one transfer with no P&L effect. A leg settles the transfer only when it is dated from the transfer's submit day through five days on, and a Mercury id the leg carries for the transfer is preferred over an older match. The transfer shows `posted` once both legs are in the feed.

```
tico finance act categorize --payload '{"feed_id":"fd_1","account_id":"acc_6100"}' --operation-id categorize:fd_1
tico finance action fa_123
```

## Statement uploads

For a bank or card Tico cannot connect, `statement_post` takes a statement file: CSV, OFX or QFX (OFX 1.x and 2.x),
base64 in `file`, 25 MB at most. It needs finance.book and acts like `reconcile`: the owner's commits, and a gate rule can
ask for approval. A mirrored book (QuickBooks, Xero) refuses it, since its rows come from the provider; Tico never writes
an upload to the provider.

- Add the account first if Tico has none for it: `money_account_add {kind: bank|card_program, name, last4?, subtype?,
  account_id?}` (finance.admin; a bot's asks the owner). It has no provider and no connection, and maps to `account_id`
  or to a new line (from 1000 for a bank or debit card, 2100 for a credit card).
- Review first: `POST /api/v2/finance/statements/preview {money_account_id, file, file_name?, signs?}` returns each row
  (`id`, `date`, `description`, `amount`, `vendor`, `attribution` from the posting rule that would apply, `status`
  `new` or `duplicate`), the tie-out `{opening, added, removed, ends, statement_says, off_by}`, how the signs were read
  (`signs: {flipped, by}`) and a `token`. It stores only that token (30 minutes).
- Post: `statement_post {money_account_id, file, file_name?, preview_token?, skip?, signs?}`. With `preview_token` the post
  is refused unless it would insert exactly the New rows that preview showed. `skip` takes row ids to leave out. The
  result is `{upload_id, new, duplicate, skipped, off_by, statement_id}`.
- New rows enter the feed (provider id `upload:<FITID or row hash>`) and post exactly as a synced Mercury or Brex row:
  vendor, posting rules, attribution, and bill, refund and card payment matching. A closing balance in the file becomes a manual
  statement for `reconcile`.
- Duplicates are strict and never inserted: a row whose file id is already in, or a feed row or hand-posted journal line
  on the account with the same amount, a day either side and the same merchant. The same file posted again to the same
  account is refused whole until its upload is undone.
- Tie-out: opening (the file's, else the books' balance the day before the file starts) plus what the rows add, against
  the statement's closing balance. A gap is a warning, never a refusal: the account then reads `off_by` (cents) in Sources
  until a reconciliation runs through the statement's end.
- Signs: amounts read money in positive. `signs` is `auto` (default), `as_shown` or `flipped`. Auto takes OFX as the file
  shows it (the standard's direction, card statements included), else a CSV type column (Sale, Debit, Payment...), else
  American Express's headers (flipped), else as shown. Pass the same `signs` to the post as to the preview.
- `statement_undo {upload_id}` takes the upload's rows back out (their entries reversed) while none is reconciled;
  otherwise it is refused naming the reconciled day.

## Sizes

A result is kept to about 4,000 tokens. `limit` (search, inbox) or `top_n` (reports) raises that to about 16,000. A
longer list keeps its first rows and ends with one row labelled "Other · n" that counts, and for reports adds up, the
rest; a paged list's `next_cursor` carries on from the last row shown. Period columns are never folded. A row too
big on its own keeps its ids and amounts and has its long text and nested lists cut; a result that still does not fit
comes back as `{"error": "too_big", "chars", "cap"}`.

## Tax

Sales tax and 1099 workpapers (`/api/v2/finance/tax/`) are filed as a whole, so only someone who sees everything (the owner,
or an Everything grant) can read them, CSV included. Anyone else is refused rather than shown partial totals. So is an
Everything viewer when a line behind the workpaper sits on a private account they lack full detail for: a sales tax
remittance line, or a 1099 vendor's expense or bill line. Payroll that feeds neither workpaper does not block them. The
Finance Owner reads the workpapers once it is granted Everything, which the owner is asked to do at setup. A sales tax
jurisdiction is added with `tax_jurisdiction_add` (`code`, `name`, a vendor contact as
`authority_id`, `due_day` 1 to 28), and a quarter's tax is remitted with `tax_remit` (`jurisdiction`, `period` such as
`2026-Q3`, optional `amount`): a bill to that authority, tagged with the quarter, counted as remitted by what is paid on it (partial payments count). Without `amount` the owed figure is read off the workpaper, so that needs full view.

- **Sales tax** (`sales-tax`, columns `period, jurisdiction, taxable_sales, exempt_sales, tax_collected, tax_remitted,
  due`): by calendar quarter from invoices dated in it. Each invoice line has a `taxable` flag (`lines[].taxable` on
  `invoice_create`), true by default for income lines on an invoice that carries a sales tax line and false otherwise.
  Taxable sales are the taxable income lines on invoices carrying that jurisdiction's tax line; exempt sales are the
  non-taxable income lines on those invoices. Due is collected less remitted, where remitted is what is paid on the
  quarter's remittance bills, matched to the quarter they are tagged for. `due_on` is the return's due day in the month
  after the quarter.
- **1099** (`1099`, columns `year, vendor, tin_on_file, cash_paid, card_paid_excluded, threshold, reportable`): per
  flagged vendor per calendar year, counting each payment by the day it was paid: the bank or card row's own date, even
  when the row was posted or matched to a bill after its month closed (the entry itself posts on the first open day). A
  reversal counts with the row it reverses. Cash paid counts bills settled from a bank or the bank's cash line and
  expenses a bank row posted to the vendor. Card money is left out and reported as `card_paid_excluded`, and a card
  refund lowers it: a card program's charge, a credit card account, a card-source entry, any feed row with a card id, a
  debit or credit card charge, refund or fee, and a card expense later matched to a bill. Agent Tools credit is neither.
  Vendor lines are matched through the contact and its name aliases, so a payment posted under a name before the contact
  existed counts. The threshold is $2,000 for 2026 and later, $600 before. Only whether a TIN is on file shows; the TIN
  stays in the vault.

Due dates are seeded once, when Finance is set up and the Finance Owner exists, and again when a jurisdiction is added:
the 1099-NEC (January 31) and each jurisdiction's quarterly return. Each is an external rule owned by the Finance Owner,
with a routine that opens its task 30 days (1099) or 14 days (sales tax) before it.

## Testing Finance without Mercury

`TICO_MERCURY_BASE` points the bank worker at another Mercury API base, such as the sandbox
(`https://api-sandbox.mercury.com/api/v1`) or a local fake. Unset, the worker calls Mercury's own API. For a local run
with no token, `scripts/finance_e2e.sh` starts `scripts/fake_mercury.py` and the demo that reads it.

## Bot cards

A bot's card is a standing card linked to its budget. Mercury limits it to its allocation, so the card can't spend
past the budget. Mercury has no single-use cards and no merchant locks, so a bot buys through a card a person has
saved on the vendor's account (`card_save`, once per vendor): a card is seen by whoever sees its holder's spend on its
budget line, so a bot sees its own cards and a manager sees its reports' cards. Each card row lists the vendor
accounts it is `saved_on` (vendor, label, who saved it, when): the first ten, oldest first; the vendor filter finds
all.

A card's cutoff freeze (its budget reached its decline or hold-payment amount) is recorded as `frozen_by: budget` on the
card row, with the budget it came from. It lifts by itself once every budget over the card has room again: a new period,
a raise that leaves room, or a hold or reserve released (checked at each hourly look and at each raise). Only decline and
hold-payment budgets at their cutoff keep a card frozen; a warn or ask budget at zero does not, nor an ad budget (its
vendor is Google Ads or Meta), which only warns. A manual unfreeze is
refused while any decline or hold-payment budget over the card is at its cutoff ("the Tools budget is used up; raise it
before unfreezing"). A freeze a person made (`frozen_by: person`), or one a person claims by freezing the card, stays
until a person unfreezes it. A pause (the budget set to 0, which takes effect now) freezes every active card on the
budget and under it, also as `frozen_by: budget`, and keeps their allocations; a raise that leaves room lifts them the
same way. A budget can't be set to a non-zero amount below what its cards reserve (each card's allocation, or what it
has used if more) plus its child budgets on any day from the change onward, including days a child's later version
raises it; the refusal names the cards to lower first. A child's amount, and a child coming back
active, is held to the same rule on its parent.

Migration 67 backfills `frozen_by: budget` on cards the action log shows a cutoff froze before the column existed (only
cards that still have an allocation; a card whose allocation is zero, or one a person froze, stays unset). An install
that already recorded migration 67 does not re-run the backfill.

`tico finance search --kind card --vendor "Acme Cloud"` answers "which of my cards works at this vendor". `card_unsave`
records that a card was removed from a vendor's account. A save is found under the vendor's contact id, its aliases and
its legacy names, so a save made before the vendor became a contact still unsaves; `card_save` refuses a second save
under any of those keys. Both are gated: a bot's `card_save` or `card_unsave` waits for a finance admin.

## Card fill

Card fill is not offered: `tico_finance_card_fill` is in no tool list (`hubtools.UNLISTED`) and has no `tico finance`
command. A call by its name still runs and returns "Card fill is not available yet"; it never takes or returns card
details.

See also [Finance Owner](bookkeeper.md).
