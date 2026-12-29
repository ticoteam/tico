-- Change only the original, untouched seed. A team may have kept Block explicitly or deleted the rule.
UPDATE org_rules
SET if_broken = 'warn',
    description = 'Built in. Checks tasks a bot files for a person and records a warning when the rule is broken.',
    version = version + 1,
    updated_at = strftime('%Y-%m-%dT%H:%M:%f000Z', 'now')
WHERE id = (SELECT json_extract(value, '$.rule') FROM registry_metadata WHERE key = 'rules.task_for_person')
  AND version = 1
  AND status = 'active'
  AND if_broken = 'block'
  AND suggested_by = 'keeper'
  AND text = 'It is an FYI or the bot''s own work, not real work for the person.';
