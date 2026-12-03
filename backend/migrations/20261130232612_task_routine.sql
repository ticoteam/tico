-- `tasks.routine`: housekeeping the server filed for a bot (an auto dream, an automation's or a due-date routine's own
-- turn), which nobody asked for and lists may leave quiet. Only task_create sets it, from trusted server producers; no
-- request body reaches it. Earlier tasks keep 0: an older auto dream is still known by its `dream.auto` event.
ALTER TABLE tasks ADD COLUMN routine INTEGER NOT NULL DEFAULT 0 CHECK (routine IN (0, 1));
