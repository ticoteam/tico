-- The open PRs that conflict with their base branch (backend/pr_conflicts.py): a few rows in a whole company.
CREATE INDEX IF NOT EXISTS task_links_pr_conflict
  ON task_links(task_id)
  WHERE kind='pr' AND state IN ('open', 'draft') AND mergeable='conflict';
