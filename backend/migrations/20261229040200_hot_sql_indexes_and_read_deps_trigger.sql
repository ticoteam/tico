-- An automation's unfinished runs (automation_triggers._queue): each due sweep asks whether one is still going, and
-- walked every run the automation ever had to find that none is. The WHERE is the query's own list, term for term.
CREATE INDEX IF NOT EXISTS automation_runs_unfinished ON automation_runs(automation_id, status, trigger_ref)
  WHERE status IN ('queued','running','waiting','held');
-- Who has asked a person for an OK (task_models.ok_askers and stakes), which read the whole table.
CREATE INDEX IF NOT EXISTS requirements_ok_added_by ON requirements(added_by_id)
  WHERE kind='ok' AND added_by_id IS NOT NULL;
-- A run's subagent and background tool events (run_view), a few of its thousands of tool events. A payload that is not
-- JSON is none of them: it must fail neither this build nor a later write of the row.
CREATE INDEX IF NOT EXISTS attempt_events_tool_async ON attempt_events(attempt_id, seq)
  WHERE kind='tool' AND CASE WHEN json_valid(payload) THEN (json_extract(payload,'$.subagent') IS NOT NULL OR
    json_extract(payload,'$.background') IS NOT NULL OR json_extract(payload,'$.status')='backgrounded') END;
-- What the people's rule checks cost (org_rule_check.people_spend): events_judge_call_cost holds every judge.call row, so
-- a month's sum passed over all of Decide's to add up these few.
CREATE INDEX IF NOT EXISTS events_judge_call_cost_people
  ON events(actor, created_at, target, json_extract(detail,'$.cost_usd'))
  WHERE action='judge.call' AND json_extract(detail,'$.people')=1;
-- A run's rows are settled again (read_deps) when something their walk reads changes. The walk reads the run's job and
-- its task, never its state, so a state change queues nothing, and a changed task queues every row that touched the run.
DROP TRIGGER IF EXISTS read_deps_attempt_update;
CREATE TRIGGER read_deps_attempt_update AFTER UPDATE OF id, bot_id, job_id, task_id ON attempts WHEN OLD.id IS NOT NEW.id OR OLD.bot_id IS NOT NEW.bot_id OR OLD.job_id IS NOT NEW.job_id OR OLD.task_id IS NOT NEW.task_id BEGIN INSERT OR IGNORE INTO read_dirty SELECT key FROM read_deps WHERE dep='a:'||OLD.id; DELETE FROM read_index WHERE key IN (SELECT key FROM read_deps WHERE dep='a:'||OLD.id); INSERT OR IGNORE INTO read_dirty SELECT key FROM read_deps WHERE dep='a:'||NEW.id; DELETE FROM read_index WHERE key IN (SELECT key FROM read_deps WHERE dep='a:'||NEW.id); END;
