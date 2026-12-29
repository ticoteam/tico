-- The Assistant's watches still waiting for an answer, by chat and by who sent them. Every reply asks for them inside
-- the write (task_effects.relay_assistant_reply), whose conditions these are, and few messages are ever one. Without
-- it each reply reads every message of its task or its chat.
CREATE INDEX IF NOT EXISTS messages_assistant_watch ON messages(conversation_id, sender_id, id)
  WHERE json_extract(refs,'$.watch')=1 AND json_extract(refs,'$.via')='assistant'
    AND json_extract(refs,'$.assistant_thread') IS NOT NULL AND json_extract(refs,'$.watch_answered') IS NULL
    AND deleted_at IS NULL AND hidden_at IS NULL AND superseded_at IS NULL;
