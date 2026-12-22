-- For finance/store/banking.py stripe_transit: the Stripe payouts by day. A large company has a payout a day beside tens
-- of thousands of posted feed rows, and the read ran over all of them inside the Stripe sync's write every 15 minutes.
CREATE INDEX IF NOT EXISTS fin_feed_txns_payouts ON fin_feed_txns(txn_date, id) WHERE kind='payout';
