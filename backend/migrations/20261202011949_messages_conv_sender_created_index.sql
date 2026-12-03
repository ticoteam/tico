-- An ask a person snoozed ends once the bot that asked writes on the task's thread after it (waiting_on._ASK_SNOOZES):
-- every Needs you read looks for that message by its conversation, its sender and a time after the snooze. With only
-- messages_conversation(conversation_id, created_at) each of the thread's later messages was read to test its sender;
-- this index seeks straight to the asker's. Index only: no table change and no trigger.
CREATE INDEX IF NOT EXISTS messages_conv_sender_created ON messages(conversation_id, sender_id, created_at);
