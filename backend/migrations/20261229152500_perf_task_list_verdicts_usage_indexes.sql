CREATE INDEX IF NOT EXISTS events_task_create_filer ON events(action, target, actor, detail)
WHERE action = 'task.create'
  AND (json_extract(CASE WHEN json_valid(detail) THEN detail END, '$.via') IS NOT NULL
       OR (actor = 'keeper' AND json_extract(CASE WHEN json_valid(detail) THEN detail END, '$.source') IS NOT NULL));

DROP INDEX IF EXISTS bot_files_task;
CREATE INDEX bot_files_task ON bot_files(task_id, archived, locator, id);

DROP INDEX IF EXISTS bot_file_versions_media;
CREATE INDEX bot_file_versions_media
  ON bot_file_versions(file_id, created_at, version, mime, blob_id, width, height, thumb_blob_id, poster_blob_id)
  WHERE mime LIKE 'image/%' OR mime LIKE 'video/%';

CREATE INDEX IF NOT EXISTS attempts_runner_created ON attempts(runner_id, created_at DESC, id);
