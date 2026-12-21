-- One owner-confirmed setup of a bot's mailbox access and sending policy (backend/modules/channels/mail/mail_setup.py).
-- `content` is the exact before and after values, scope and preparer the confirms bind (its sha256 in content_hash);
-- `confirms` is {part: {by, at}}. Its events are append-only audit_log rows on `mail_setup:<id>`.
CREATE TABLE mail_setups(
    id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    mailbox_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('proposed','active','declined','voided','failed','revoked','expired')),
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    prepared_by TEXT NOT NULL,
    requested_by TEXT,
    confirms TEXT NOT NULL DEFAULT '{}',
    expires_at TEXT NOT NULL,
    ends_at TEXT,
    applied_at TEXT,
    ended_at TEXT,
    ended_by TEXT,
    result TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX mail_setups_bot_mailbox ON mail_setups(bot_id, mailbox_id, state);
CREATE INDEX mail_setups_ends ON mail_setups(state, ends_at);
