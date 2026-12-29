-- entities.mentions_count is counted again on each write that names the entity, under the write lock. Without `status`
-- in an index that opened every mention row of the entity (tens of thousands for a common one).
CREATE INDEX IF NOT EXISTS entity_mentions_linked ON entity_mentions(entity_id) WHERE status = 'linked';
