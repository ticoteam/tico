-- What a Stripe sync looks for in its write transactions (store.banking stripe_waiting, stripe_unsettled,
-- stripe_summary_rows and stripe_deposits): the few feed rows still waiting to post, without walking the account's
-- whole history of posted ones.
CREATE INDEX IF NOT EXISTS fin_feed_txns_unposted
  ON fin_feed_txns(money_account_id, txn_date, id)
  WHERE status = 'new' AND entry_id IS NULL;

-- store.banking.stripe_transit: the posted payouts alone, not every posted sale, fee and bank row up to a day.
CREATE INDEX IF NOT EXISTS fin_feed_txns_payouts
  ON fin_feed_txns(money_account_id, txn_date, id)
  WHERE kind = 'payout' AND status = 'posted';
