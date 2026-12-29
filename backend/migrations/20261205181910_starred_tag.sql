-- The built-in Starred tag every teammate lists (task_privacy._listed_alone), told by its kind 'builtin', which no one can
-- make (hubdb_tags.TAG_KINDS). A team's own older tag keyed `starred` keeps its key, kind and privacy; the built-in then
-- takes a free key of its own. The Library finds it by its kind, never by its key.
INSERT INTO tags(id, key, label, kind, created_at, updated_at)
SELECT lower(hex(randomblob(16))),
       CASE WHEN EXISTS (SELECT 1 FROM tags WHERE key = 'starred') THEN 'starred-' || lower(hex(randomblob(4))) ELSE 'starred' END,
       'Starred', 'builtin', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE NOT EXISTS (SELECT 1 FROM tags WHERE kind = 'builtin');
