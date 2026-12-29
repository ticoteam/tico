-- A thread's messages in order, with each one's id. A reader with many deliveries has their unread bot posts found from
-- each thread's messages past their mark (thread_reads._subtree_unread_sql), one delivery looked up a message. With the
-- id in the index, a post never delivered to them is passed over without its row, which holds its body, being read.
DROP INDEX IF EXISTS messages_thread_seq;
CREATE INDEX messages_thread_seq ON messages(conversation_id, seq, id);
