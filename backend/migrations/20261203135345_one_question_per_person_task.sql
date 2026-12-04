-- An answered approval or a linked PR merge settles a question already waiting at that point.
UPDATE question_marks AS mark
SET cleared_at = strftime('%Y-%m-%dT%H:%M:%fZ','now'), cleared_reason = 'approval', cleared_by_id = person_id
WHERE task_id <> '' AND cleared_at IS NULL AND EXISTS (
  SELECT 1 FROM visits v
  JOIN answers a ON a.visit_id = v.id
  JOIN requirements r ON r.id = a.requirement_id
  WHERE v.task_id = mark.task_id AND a.by_id = mark.person_id AND a.undone_at IS NULL
    AND ((r.kind = 'ok' AND a.answer = 'ok') OR (r.kind = 'page' AND r.stage_id IS NOT NULL AND a.answer IN ('ok','no')))
    AND a.created_at >= coalesce(mark.given_at,mark.created_at)
);

UPDATE question_marks AS mark
SET cleared_at = strftime('%Y-%m-%dT%H:%M:%fZ','now'), cleared_reason = 'pr_merged'
WHERE task_id <> '' AND cleared_at IS NULL AND EXISTS (
  SELECT 1 FROM task_links pr
  LEFT JOIN item_metadata m ON pr.source = 'github' AND pr.item_type = 'pr'
    AND m.source = pr.source AND m.item_type = pr.item_type AND m.item_key = pr.item_key
  WHERE pr.task_id = mark.task_id AND pr.kind = 'pr' AND julianday(coalesce(
    CASE WHEN json_extract(m.fields,'$.state') = 'merged' THEN json_extract(m.fields,'$.merged_at') END,
    -- GitHub reports UTC seconds. Older Tico versions sometimes stored observation time with fractional seconds.
    CASE WHEN pr.state IN ('merged','shipped') AND pr.pr_merged_at GLOB '????-??-??T??:??:??Z' THEN pr.pr_merged_at END
  )) >= julianday(coalesce(mark.given_at,mark.created_at))
);

-- Keep the latest question for each person. The clear trigger removes the older cards from the chat.
WITH ordered AS (
  SELECT id, row_number() OVER (
    PARTITION BY task_id, person_id ORDER BY coalesce(given_at,created_at) DESC, id DESC
  ) AS place
  FROM question_marks WHERE task_id <> '' AND cleared_at IS NULL
)
UPDATE question_marks
SET cleared_at = strftime('%Y-%m-%dT%H:%M:%fZ','now'), cleared_reason = 'replaced'
WHERE id IN (SELECT id FROM ordered WHERE place > 1);

CREATE UNIQUE INDEX question_marks_one_open_per_person_task
ON question_marks(task_id, person_id) WHERE task_id <> '' AND cleared_at IS NULL;

-- Older builds could mark a merge final before recording its time. Re-read it if a linked question is still open.
-- GitHub uses one connection. Match on the PR key so this works before connection IDs are added.
UPDATE item_metadata AS meta
SET final_at = NULL, due_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
WHERE source = 'github' AND item_type = 'pr' AND final_at IS NOT NULL
  AND json_extract(fields,'$.state') = 'merged' AND coalesce(json_extract(fields,'$.merged_at'), '') = ''
  AND EXISTS (
    SELECT 1 FROM task_links link JOIN question_marks mark ON mark.task_id = link.task_id
    WHERE link.source = 'github' AND link.item_type = 'pr' AND link.item_key = meta.item_key
      AND mark.cleared_at IS NULL
  );
