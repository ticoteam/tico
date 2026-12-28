-- How people want this Pool used, in plain English: what the Pool keeper's Decide reads (backend/pool_keeper.py).
ALTER TABLE compute_pools ADD COLUMN guidance TEXT NOT NULL DEFAULT '';
