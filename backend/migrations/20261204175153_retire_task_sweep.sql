-- Agent Ops' daily "Sweep stuck tasks" routine is no longer seeded: the never-stuck check and Health watch for stuck
-- work. The one Tico seeded (routine key `task-sweep` on the fleet maintainer `botops`) is deleted as a person's delete
-- of a routine is (backend/routines.py `remove`): its automation once the cutover moved it, else its schedule row. Its
-- runs and history stay. Running this again changes nothing.
UPDATE automations
SET deleted_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
    enabled = 0,
    next_due_at = NULL
WHERE deleted_at IS NULL
  AND id IN (
    SELECT m.automation FROM redesign_migrated m JOIN schedules s ON s.id = m.id
    WHERE m.kind = 'routine' AND s.bot = 'botops' AND s.routine_key = 'task-sweep'
  );

UPDATE schedules
SET deleted_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
    next_due_at = NULL
WHERE deleted_at IS NULL AND bot = 'botops' AND routine_key = 'task-sweep';
