CREATE INDEX IF NOT EXISTS automation_runs_claimed ON automation_runs(status, claimed_at)
  WHERE claimed_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS automation_runs_wake ON automation_runs(status, wake_at)
  WHERE wake_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS automation_mail_claimed ON automation_mail_actions(claimed_at)
  WHERE state='claimed';
CREATE INDEX IF NOT EXISTS update_queue_open ON update_queue(state, day, bot)
  WHERE state IN ('queued','sent');
CREATE INDEX IF NOT EXISTS maintenance_run_steps_pending ON maintenance_run_steps(step)
  WHERE status='pending';
