-- A payment is looked up by its Mercury request and by the bank row it settled as (backend/modules/finance/finance/
-- store/banking.py: payment_by_request, direct_payment, payments_by_requests, payments_by_txn). Each bank row a sync
-- takes in and each page of feed rows a restricted viewer reads asks these, and without an index each one scanned every
-- payment ever sent. Both keys are unset until Mercury answers, so the indexes hold only the payments that have one.
CREATE INDEX IF NOT EXISTS fin_payments_request ON fin_payments(provider_request_id) WHERE provider_request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS fin_payments_txn ON fin_payments(provider_txn_id) WHERE provider_txn_id IS NOT NULL;
