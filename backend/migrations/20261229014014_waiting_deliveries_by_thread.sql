-- One reader's open deliveries by thread (thread_views._to_viewer_roots). A read of what is new for someone passes over
-- the threads with nothing past their mark from this index alone, without reading a message for each delivery in them:
-- a person with thousands of read-in-place deliveries otherwise reads thousands of messages to find a few new ones.
CREATE INDEX IF NOT EXISTS message_deliveries_waiting_thread
  ON message_deliveries(recipient, thread_id, message_id, reason, state)
  WHERE state IN ('pending','delivered','capped','held');
