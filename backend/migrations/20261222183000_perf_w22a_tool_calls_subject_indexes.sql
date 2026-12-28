-- Disjoint covering indexes for per-subject last-use seeks in api_tools.access_rows;
-- bot/actor lead so tool_calls_by_tool(tool_id, created_at DESC, ...) is never displaced.
CREATE INDEX IF NOT EXISTS tool_calls_bot_tool_created ON tool_calls(bot, tool_id, created_at DESC) WHERE bot <> '';
CREATE INDEX IF NOT EXISTS tool_calls_actor_tool_created ON tool_calls(actor, tool_id, created_at DESC) WHERE bot = '';
