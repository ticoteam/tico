CREATE INDEX IF NOT EXISTS conversations_unread_threads_cover
  ON conversations(last_unread_seq, root_id, id)
  WHERE archived_at IS NULL AND closed_at IS NULL AND last_unread_seq>0;

CREATE INDEX IF NOT EXISTS thread_followers_actor_thread_read
  ON thread_followers(actor, thread_id, last_read_seq);

CREATE INDEX IF NOT EXISTS message_deliveries_addressed_cover
  ON message_deliveries(recipient, reason, state, message_id, thread_id, root_id)
  WHERE reason IN ('mention','ask','assign','addressed','reply') AND state IN ('pending','delivered','read');

-- The sidebar also checks legacy participants stored in JSON. Only non-task roots need that scan.
CREATE INDEX IF NOT EXISTS conversations_open_non_task_roots
  ON conversations(id)
  WHERE parent_id IS NULL AND archived_at IS NULL AND closed_at IS NULL AND COALESCE(audience,'participants')<>'task';
