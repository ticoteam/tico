-- Distinguish terminal CI completion from cancellation before the first reserve.
ALTER TABLE cancelled ADD COLUMN reason TEXT NOT NULL DEFAULT 'cancelled';
