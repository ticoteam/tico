-- What a bot did during its runs (turns.annotate) is read by sender, kind and a time window: messages_from_kind ends in
-- created_at so the window is a range in the index, not every message the bot ever sent of those kinds. Its leading
-- columns stay (sender_id, kind), so the lookups that used it still do.
DROP INDEX IF EXISTS messages_from_kind;
CREATE INDEX messages_from_kind ON messages(sender_id, kind, created_at);
-- The links a bot added during its runs, by who added them and when.
CREATE INDEX IF NOT EXISTS task_links_added_by ON task_links(added_by, created_at);
-- A tool's uses over the last month by agent (tool_guides.usage, api_tools.activity) are read from the index alone,
-- not one table row per call. Its leading columns stay (tool_id, created_at DESC).
DROP INDEX IF EXISTS tool_calls_by_tool;
CREATE INDEX tool_calls_by_tool ON tool_calls(tool_id, created_at DESC, bot, actor);
-- A task's messages by `message_refs.ref_task_id` (the trust and lend checks of Agent Ops, POST /github/token): the
-- view's exact expression, so `ref_task_id=?` is a search, not a read of every message. Only messages naming a task.
CREATE INDEX IF NOT EXISTS messages_ref_task_id ON messages(
  CASE WHEN json_valid(refs,6) THEN CASE WHEN json_type(refs,'$.task')='array' THEN json_extract(refs,'$.task[0]')
  ELSE json_extract(refs,'$.task') END END
) WHERE CASE WHEN json_valid(refs,6) THEN CASE WHEN json_type(refs,'$.task')='array' THEN json_extract(refs,'$.task[0]')
  ELSE json_extract(refs,'$.task') END END IS NOT NULL;
