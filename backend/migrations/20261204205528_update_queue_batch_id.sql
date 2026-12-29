-- The learnings and suggestions batch an update request delivers: new for each cadence occurrence, kept by its
-- retries, so a second request on the same day never repeats the first one's batch (backend/updates.py batch_of).
-- A row without one is its own batch, as before.
ALTER TABLE update_queue ADD COLUMN batch_id TEXT;
