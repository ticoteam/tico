-- Decide's newest answer about each item of a person's Inbox (backend/inbox_cache.py), kept across restarts. It is read
-- only when every part of its key still matches: the rules' digest, the question set's label and the digest of the
-- item's input. Rows past their week, or under rules or a label no longer the person's, are pruned as answers land.
CREATE TABLE inbox_answers (
    person_id TEXT NOT NULL,
    item_ref TEXT NOT NULL,
    rules_digest TEXT NOT NULL,
    label TEXT NOT NULL,
    input_digest TEXT NOT NULL,
    item_version TEXT NOT NULL DEFAULT '',
    priority REAL NOT NULL,
    needs_me REAL NOT NULL,
    hide REAL NOT NULL,
    answered_at REAL NOT NULL,
    PRIMARY KEY (person_id, item_ref)
) WITHOUT ROWID;
CREATE INDEX inbox_answers_answered ON inbox_answers(answered_at);
