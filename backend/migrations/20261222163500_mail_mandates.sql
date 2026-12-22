-- An owner's standing mandate for one bot's mailbox setup (backend/modules/channels/mail/mail_mandate.py).
-- `content` is the exact agent, bot, mailbox, limits and expiry the owner signs (its sha256 in content_hash); `signs` is
-- {part: {by, at, how, content_sha256, draft, reply}}, the last two for a typed yes; `baseline` is what the bot's access
-- and sending rules stood at when it was drafted. Its events are append-only audit_log rows on `mail_mandate:<id>`.
CREATE TABLE mail_mandates(
    id TEXT PRIMARY KEY,
    agent TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    mailbox_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('draft','active','declined','voided','revoked','expired')),
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    drafted_by TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    signs TEXT NOT NULL DEFAULT '{}',
    baseline TEXT NOT NULL,
    draft_expires_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    signed_at TEXT,
    ended_at TEXT,
    ended_by TEXT,
    result TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX mail_mandates_one_active ON mail_mandates(bot_id, mailbox_id) WHERE state='active';
CREATE INDEX mail_mandates_mailbox ON mail_mandates(mailbox_id, state);
-- Each setup applied under a mandate, and the owner's own message that asked for it: one message is used once. `lines`
-- is what its notice says when it replaced one: [{setting, before, after}] across both. The setup's own before values
-- are the ones it goes back to.
CREATE TABLE mail_mandate_uses(
    setup_id TEXT PRIMARY KEY,
    mandate_id TEXT NOT NULL,
    message_id TEXT NOT NULL UNIQUE,
    message_sha256 TEXT NOT NULL,
    asked_by TEXT NOT NULL,
    used_at TEXT NOT NULL,
    lines TEXT
);
CREATE INDEX mail_mandate_uses_mandate ON mail_mandate_uses(mandate_id, used_at);
-- A signer's message to the agent a mandate names, noted as it is sent from their own signed-in session: the only kind
-- that starts a use. The hash is of what they typed, so a later edit no longer matches.
CREATE TABLE mail_mandate_asks(
    message_id TEXT PRIMARY KEY,
    person TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    sent_at TEXT NOT NULL
);
-- Each message by which Tico asked one person to sign a mandate: the only messages a typed yes can answer, and only
-- that person's. No client writes here.
CREATE TABLE mail_mandate_drafts(
    message_id TEXT PRIMARY KEY,
    mandate_id TEXT NOT NULL,
    person TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    sent_at TEXT NOT NULL
);
