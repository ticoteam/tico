-- Drop four strict-prefix indexes already covered by wider indexes in baseline.sql.
DROP INDEX IF EXISTS events_action_ts;
DROP INDEX IF EXISTS history_events_kind;
DROP INDEX IF EXISTS attempts_created;
DROP INDEX IF EXISTS assistant_actions_owner;
