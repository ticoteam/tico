-- Who made the versions of each file: a page of files asks it for every row, and without this read each version's row.
CREATE INDEX IF NOT EXISTS bot_file_versions_file_actor ON bot_file_versions(file_id, actor);
