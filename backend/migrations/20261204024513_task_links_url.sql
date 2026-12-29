-- GET /api/v2/tasks?link_url= finds the tasks linking one URL, compared without case (task_list_routes._linked_url):
-- without this it scanned every link.
CREATE INDEX IF NOT EXISTS task_links_url ON task_links(url COLLATE NOCASE);
