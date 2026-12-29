-- Reads of the claim and of Health that found a few rows by walking many. Each index is partial, so it holds only the
-- rows its one read asks for.

-- Tico's instructions to a task's bot (task_wakes.instructions), in order. Before it, a company with statistics read
-- every message Tico ever sent to find one task's.
CREATE INDEX IF NOT EXISTS messages_task_instructions
  ON messages(json_extract(refs, '$.task'), created_at)
  WHERE sender_id='keeper' AND json_extract(refs, '$.instructions') IN (1, 'all');

-- Why a bot was last paused (fleet_check.prime_pause_reasons), without its working and idle rows.
CREATE INDEX IF NOT EXISTS bot_status_history_paused
  ON bot_status_history(bot, started_at DESC, reason)
  WHERE state='paused';

-- The work Pools moved off silent computers (health_fleet.silent_computers), read from the index alone.
CREATE INDEX IF NOT EXISTS events_base_moved
  ON events(actor, action, created_at, detail)
  WHERE action='cloud_machine.base_moved';
