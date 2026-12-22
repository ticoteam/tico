-- History filtered by an agent or a team (backend/history_log.py) reads the newest rows of theirs. The indexes that
-- order it now also hold who each row is about, so other people's rows are passed over inside the index, before their
-- row is read and checked for who may see it. The leading columns stay, so every read that used them still does.
DROP INDEX IF EXISTS history_events_kind_created_id;
CREATE INDEX history_events_kind_created_id ON history_events(subject_type, kind, created_at, id, actor_id, subject_id);
DROP INDEX IF EXISTS attempts_created_id;
CREATE INDEX attempts_created_id ON attempts(created_at, id, bot_id);
