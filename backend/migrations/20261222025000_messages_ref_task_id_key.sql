-- Messages naming their task under `$.task_id`, as messages_ref_task_id holds those naming it under `$.task`. With both,
-- a task's waiting run is found from the task's own messages when many jobs wait on the server
-- (views_machines.TASK_WAIT_LONG_QUEUE_SQL), not by reading the message of every one of them.
CREATE INDEX IF NOT EXISTS messages_ref_task_id_key ON messages(
  CASE WHEN json_valid(refs,6) THEN CASE WHEN json_type(refs,'$.task_id')='array' THEN json_extract(refs,'$.task_id[0]')
  ELSE json_extract(refs,'$.task_id') END END
) WHERE CASE WHEN json_valid(refs,6) THEN CASE WHEN json_type(refs,'$.task_id')='array' THEN json_extract(refs,'$.task_id[0]')
  ELSE json_extract(refs,'$.task_id') END END IS NOT NULL;
