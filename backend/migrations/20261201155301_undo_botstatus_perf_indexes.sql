-- An Undo of Done asks, inside its write, whether anything acted on the task since (task_engine._consumed_since), and a
-- completed turn asks whether it superseded a bot's stopped wake on the task (wake_retry.moved_on). Each is a seek on
-- one of these instead of a scan of the whole table. Indexes only: no table change and no trigger.
CREATE INDEX IF NOT EXISTS rule_task_runs_task_rev ON rule_task_runs(task_id, revision) WHERE fired = 1;
CREATE INDEX IF NOT EXISTS webhook_sends_subject_created ON webhook_sends(subject, created_at);
CREATE INDEX IF NOT EXISTS outbound_actions_task_created ON outbound_actions(task_id, created_at);
CREATE INDEX IF NOT EXISTS attempts_task_bot_state_started ON attempts(task_id, bot_id, state, started_at);
