-- The built-in Starred tag every teammate lists (task_privacy._listed_alone). Its kind 'builtin' is one no one can
-- make (hubdb_tags.TAG_KINDS), so a team's own older tag keyed `starred` keeps its kind and its privacy.
INSERT INTO tags(id, key, label, kind, created_at, updated_at)
SELECT lower(hex(randomblob(16))), 'starred', 'Starred', 'builtin', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
       strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE NOT EXISTS (SELECT 1 FROM tags WHERE key = 'starred');
