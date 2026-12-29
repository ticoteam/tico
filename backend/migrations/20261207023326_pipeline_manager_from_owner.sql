-- A pipeline has one Manager (person or agent): a pipeline with no manager takes its owner as Manager. Where both
-- were set the manager is kept. owner_id stays in the table: one check still reads it (pipeline_settings
-- _held_to_named_oks: a board that had an owner holds its Manager on loosening a person's OK), so the column must not
-- be dropped until that check changes.
UPDATE pipelines
SET manager_id = owner_id
WHERE (manager_id IS NULL OR manager_id = '')
  AND owner_id IS NOT NULL
  AND owner_id <> '';
