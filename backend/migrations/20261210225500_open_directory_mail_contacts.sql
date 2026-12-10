-- Contacts and organizations discovered from Directory-feeding mailboxes are company-visible (matching meeting
-- contacts), while email messages and threads remain private to mailbox readers.
UPDATE entity_sources
SET visibility = 'company'
WHERE source_type = 'mailbox' AND visibility = 'restricted';
