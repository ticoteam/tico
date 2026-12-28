-- Keep entities that were restricted before any mailbox source existed (e.g. Finance-book-first organizations and
-- personal note_me entities) and mailboxes whose effective Directory feed is off or stopped restricted.
-- Fixes 20261210225500_open_directory_mail_contacts.sql, which promoted every restricted mailbox source to company
-- without checking pre-existing restricted sources or effective mailbox feed state.
UPDATE entity_sources
SET visibility = 'restricted'
WHERE source_type = 'mailbox'
  AND visibility = 'company'
  AND (
    EXISTS (
      SELECT 1 FROM entity_sources other
      WHERE other.entity_id = entity_sources.entity_id
        AND other.visibility = 'restricted'
        AND other.source_type != 'mailbox'
        AND other.created_at <= (
          SELECT MIN(first_mb.created_at) FROM entity_sources first_mb
          WHERE first_mb.entity_id = entity_sources.entity_id
            AND first_mb.source_type = 'mailbox'
        )
    )
    OR EXISTS (
      SELECT 1 FROM mailboxes m
      WHERE m.id = entity_sources.source_id
        AND (
          m.status = 'stopped'
          OR (
            m.feeds_directory = 0
            AND (
              m.person_id IS NOT NULL
              OR NOT EXISTS (
                SELECT 1 FROM mailbox_accesses a
                WHERE a.mailbox_id = m.id
                  AND a.grantee_type = 'bot'
              )
            )
          )
        )
    )
  );
