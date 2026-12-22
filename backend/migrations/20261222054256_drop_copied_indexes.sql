-- Each has exactly the same key as another index of its table (messages_sender_kind_created and
-- task_links_added_by_created), so every message and task link was written into both for nothing.
DROP INDEX IF EXISTS messages_from_kind;
DROP INDEX IF EXISTS task_links_added_by;
