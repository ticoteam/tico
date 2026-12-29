-- A person's Assistant has many threads, each its own personal room (room_key 'assistant'); every other personal room
-- stays one per owner and key. The leading columns stay (owner_id, room_key) under the same condition, so the lookups
-- that used this index still do; an Assistant room's id makes it unique on its own.
DROP INDEX IF EXISTS one_active_personal_room;
CREATE UNIQUE INDEX one_active_personal_room ON conversations(owner_id,room_key,CASE WHEN room_key='assistant' THEN id ELSE '' END) WHERE scope='personal' AND closed_at IS NULL;
