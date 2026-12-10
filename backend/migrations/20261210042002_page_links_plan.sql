-- One plan page per company or teammate node; scoped away from task: document roles.
CREATE UNIQUE INDEX IF NOT EXISTS page_links_plan ON page_links(target)
WHERE role = 'plan' AND target NOT LIKE 'task:%';
