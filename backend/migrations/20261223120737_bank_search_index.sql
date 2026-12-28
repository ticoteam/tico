-- A text search over the bank feed (finance/store/banking.py feed_page) compares the words in the index itself. A feed
-- row holds the bank's whole raw answer, so a search that found little read the account's every row from disk to look at
-- two short columns. The leading columns stay, so every read that used this index still does.
DROP INDEX IF EXISTS fin_feed_txns_account_day;
CREATE INDEX fin_feed_txns_account_day ON fin_feed_txns(money_account_id, txn_date, id, counterparty, description);
