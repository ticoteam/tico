-- A task's cover (backend/task_reads.py COVERS_FILES_SQL): only the picture versions, not every page and script.
CREATE INDEX IF NOT EXISTS bot_file_versions_media
ON bot_file_versions(file_id, created_at, version)
WHERE mime LIKE 'image/%' OR mime LIKE 'video/%';

-- A task's request (hubdb_tasks.task_request): its first message, not every comment on the task and a sort.
CREATE INDEX IF NOT EXISTS messages_task_request
ON messages(json_extract(refs, '$.task'), created_at)
WHERE json_extract(refs, '$.task') IS NOT NULL
  AND json_extract(refs, '$.request')=1
  AND deleted_at IS NULL;
