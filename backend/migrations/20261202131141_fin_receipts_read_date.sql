-- Receipt matching reads the open receipts whose read date falls in a feed row's window (finance/store/receipts.py
-- open_near, and open_read for the hourly pass). The (book_id, status, created_at) index narrowed those to the open
-- statuses and then checked every open receipt's read date; with read_date in the key each status is a date-range seek.
CREATE INDEX IF NOT EXISTS fin_receipts_read ON fin_receipts(book_id, status, read_date);
