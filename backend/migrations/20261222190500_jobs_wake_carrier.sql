-- The jobs a digest or a room's newest notice carries, by the job that carries them. The duplicate check each queued
-- job runs (backend/wake_presets.py _DUPLICATE) starts from the bot's live jobs and looks up what they carry.
CREATE INDEX IF NOT EXISTS jobs_wake_carrier ON jobs(wake_carrier) WHERE wake_carrier IS NOT NULL;
