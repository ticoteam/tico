CREATE INDEX IF NOT EXISTS org_rule_breaks_task
    ON org_rule_breaks(task_id, created_at) WHERE task_id <> '' AND message_id = '';
