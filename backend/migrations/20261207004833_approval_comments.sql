-- A stage's Human approval asks in a comment on the task's thread (backend/approval_asks.py), not as a Needs you card.
-- `approval_asks`: one comment per round of a people-only OK on a visit (`round`: when it was asked again after a send
-- back, '' for the first), naming the person it @mentions. `approval_replies`: a reply to it that the decision model
-- judges once (`pending` while owed), and the answer it wrote when it approved or sent back. An OK still open when
-- this runs gets its comment on the never-stuck pass after the upgrade; nothing it was answered with changes.
CREATE TABLE IF NOT EXISTS approval_asks (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    visit_id TEXT NOT NULL,
    requirement_id TEXT NOT NULL,
    round TEXT NOT NULL DEFAULT '',
    person_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (visit_id, requirement_id, round)
);
CREATE INDEX IF NOT EXISTS approval_asks_task ON approval_asks(task_id);
CREATE TABLE IF NOT EXISTS approval_replies (
    message_id TEXT PRIMARY KEY,
    ask_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    by_id TEXT NOT NULL,
    verdict TEXT NOT NULL DEFAULT 'pending'
        CHECK (verdict IN ('pending', 'approve', 'send_back', 'unsure', 'error', 'moot')),
    answer_id TEXT,
    reason TEXT NOT NULL DEFAULT '',
    cost_usd REAL NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    due_at TEXT,
    created_at TEXT NOT NULL,
    judged_at TEXT
);
CREATE INDEX IF NOT EXISTS approval_replies_task ON approval_replies(task_id);
CREATE INDEX IF NOT EXISTS approval_replies_owed ON approval_replies(due_at) WHERE verdict = 'pending';
