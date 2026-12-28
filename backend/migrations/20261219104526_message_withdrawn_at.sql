-- When the author took back the @s in a message (thread_edits.withdraw_mentions). The message stays in its thread; its
-- mentions stop counting as open, so the Inbox items they raised leave. A new @ or message raises them again as usual.
ALTER TABLE messages ADD COLUMN withdrawn_at TEXT;
