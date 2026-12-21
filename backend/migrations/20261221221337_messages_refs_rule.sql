-- The rule a message came from (backend/rules.py), so "Why is this here?" counts a rule's tasks by seeking it
-- (backend/why_here.py) as it does an automation's (messages_refs_automation), not by reading every message.
CREATE INDEX IF NOT EXISTS messages_refs_rule
  ON messages(json_extract(refs, '$.rule'), created_at DESC)
  WHERE json_extract(refs, '$.rule') IS NOT NULL;
