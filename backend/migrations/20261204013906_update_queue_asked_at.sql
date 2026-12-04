-- When a scheduled (not redo) request for this author and day was asked: kept when the row is later redone in place,
-- so a redo never makes the cadence forget the slot it already asked (backend/updates.py last_asked and requeue).
ALTER TABLE update_queue ADD COLUMN asked_at TEXT;
