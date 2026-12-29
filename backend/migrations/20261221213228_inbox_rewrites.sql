-- Grounded one-shot Inbox ask rewrites (backend/inbox_rewrite.py), kept across restarts.
-- Stores only validated ask/context output with the SHA-256 digest of the full durable RewriteKey
-- (durable workspace, viewer, item_ref, source_version, source_digest, prompt_version, model, config_digest).
-- Rows are read only when key_digest matches and rewritten_at is within the non-sliding 7-day TTL.
-- A viewer's rows are deleted on rewrite settings change/off; expired rows are pruned in bounded batches.
CREATE TABLE inbox_rewrites (
    person_id TEXT NOT NULL,
    item_ref TEXT NOT NULL,
    key_digest TEXT NOT NULL,
    ask TEXT NOT NULL,
    context TEXT,
    rewritten_at REAL NOT NULL,
    PRIMARY KEY (person_id, item_ref)
);
CREATE INDEX inbox_rewrites_rewritten ON inbox_rewrites(rewritten_at);
