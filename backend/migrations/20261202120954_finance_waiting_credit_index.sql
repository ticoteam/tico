-- The money-in rows that wait for a card payment's other side (backend/modules/finance/finance/store/banking.py
-- waiting_credits, read at the end of each Mercury and Brex sync). They are few among an account's whole history, and
-- the account's date index walked all of it to find them. The predicate is waiting_credits' own, term for term, so
-- SQLite may use this index for it; a row leaves the index once it posts, is taken by a card or reconciled.
CREATE INDEX IF NOT EXISTS fin_feed_txns_waiting_credit ON fin_feed_txns(money_account_id, txn_date, id)
  WHERE status='new' AND entry_id IS NULL AND pending=0 AND amount>0 AND card_id IS NULL
  AND (request_id IS NULL OR request_id='') AND reconciliation_id IS NULL;
