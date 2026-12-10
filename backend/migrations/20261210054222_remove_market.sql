-- Market is gone (backend/modules/market, the Market page and `tico market`). Listening stays: its own tables are not
-- touched. Nothing of Market's is kept: its tables, full-text index and triggers, its setup rings, its history rows,
-- its pages in Docs, its routines and its briefing, and the Directory's citations
-- of its evidence. The Directory's own tables (entities, entity_links...) stay.
DROP TRIGGER IF EXISTS entities_fts_ai;
DROP TRIGGER IF EXISTS entities_fts_ad;
DROP TRIGGER IF EXISTS entities_fts_au;
DROP TRIGGER IF EXISTS market_evidence_ai;
DROP TRIGGER IF EXISTS market_evidence_ad;
DROP TRIGGER IF EXISTS market_evidence_au;
DROP TRIGGER IF EXISTS changes_setup_entities_insert;
DROP TRIGGER IF EXISTS changes_setup_entities_update;
DROP TRIGGER IF EXISTS changes_setup_entities_delete;
DROP TRIGGER IF EXISTS changes_setup_market_pages_insert;
DROP TRIGGER IF EXISTS changes_setup_market_pages_update;
DROP TRIGGER IF EXISTS changes_setup_market_pages_delete;
DROP TRIGGER IF EXISTS changes_setup_market_task_insert;
DROP TRIGGER IF EXISTS changes_setup_market_task_update;
DROP TRIGGER IF EXISTS changes_setup_market_docs_insert;
DROP TRIGGER IF EXISTS changes_setup_market_docs_update;
DROP TRIGGER IF EXISTS changes_setup_market_docs_delete;
DROP TRIGGER IF EXISTS changes_setup_market_docs_archive;

-- Market's pages in Docs go with it: their search rows, their versions and the docs.
-- market_docs names each doc, so they go once it has been dropped.
CREATE TEMP TABLE market_docs_gone AS SELECT doc_id FROM market_docs;

-- History of Market's subjects: the append-only guard let only an erased entity's or link's rows go, so it is put back
-- without the Market exceptions once those rows are gone.
DROP TRIGGER IF EXISTS history_events_no_delete;
DELETE FROM history_events
WHERE subject_type IN ('market_entity', 'market_edge', 'market_evidence', 'market_document');
CREATE TRIGGER history_events_no_delete BEFORE DELETE ON history_events
WHEN OLD.subject_type <> 'task' BEGIN
  SELECT RAISE(ABORT, 'history_events is append-only');
END;

DROP INDEX IF EXISTS market_citations_evidence;
DROP INDEX IF EXISTS market_insights_status;
DROP INDEX IF EXISTS market_insights_source_ref;
DROP INDEX IF EXISTS market_sizes_segment;
DROP INDEX IF EXISTS market_figures_segment;
DROP INDEX IF EXISTS market_evidence_fts_rowid;
DROP INDEX IF EXISTS entity_watches_active;
DROP INDEX IF EXISTS entity_watches_entity;
DROP INDEX IF EXISTS market_turn_sources_of;

DROP TABLE IF EXISTS market_fts;
DROP TABLE IF EXISTS market_citations;
DROP TABLE IF EXISTS market_figures;
DROP TABLE IF EXISTS market_sizes;
DROP TABLE IF EXISTS market_insights;
DROP TABLE IF EXISTS market_evidence;
DROP TABLE IF EXISTS market_sources;
DROP TABLE IF EXISTS market_docs;
DROP TABLE IF EXISTS market_pages;
DROP TABLE IF EXISTS market_briefings;
DROP TABLE IF EXISTS market_turn_sources;
DROP TABLE IF EXISTS market_events;
DROP TABLE IF EXISTS entity_watches;
DROP TABLE IF EXISTS market_watches;
DROP TABLE IF EXISTS market_edges;
DROP TABLE IF EXISTS market_entity_keys;
DROP TABLE IF EXISTS market_entities;
DELETE FROM docs_fts WHERE rowid IN (SELECT rowid FROM docs WHERE id IN (SELECT doc_id FROM market_docs_gone));
DELETE FROM doc_versions WHERE doc_id IN (SELECT doc_id FROM market_docs_gone);
DELETE FROM docs WHERE id IN (SELECT doc_id FROM market_docs_gone);
DROP TABLE market_docs_gone;
-- Merge the search index so the deleted pages leave nothing in it.
INSERT INTO docs_fts(docs_fts) VALUES ('optimize');

-- The Directory's rows named Market's evidence; that evidence is gone.
UPDATE entity_values SET evidence_id = NULL WHERE evidence_id IS NOT NULL;
UPDATE entity_value_history SET evidence_id = NULL WHERE evidence_id IS NOT NULL;
UPDATE entity_notes SET evidence_id = NULL WHERE evidence_id IS NOT NULL;
UPDATE entity_links SET evidence_id = NULL WHERE evidence_id IS NOT NULL;

-- A bet's wrong-if is its own words now, never a Market thesis.
UPDATE strategy_bets SET wrong_if = NULL
WHERE json_valid(wrong_if) AND json_extract(wrong_if, '$.kind') = 'thesis';

-- The Market briefing, and the Librarian's and Strategy Owner's Market routines.
DELETE FROM automations WHERE id = 'auto_builtin_market_briefing';
UPDATE automations SET enabled = 0, deleted_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE deleted_at IS NULL AND json_valid(flow) AND json_extract(flow, '$.source.kind') = 'routine'
  AND json_extract(flow, '$.source.id') IN (
    'librarian:curate-the-market', 'librarian:urgent-market-insight', 'librarian:customer-themes',
    'librarian:market-setup', 'librarian:size-the-market', 'librarian:write-the-briefing',
    'strategy-owner:market-briefing'
  );
UPDATE schedules SET deleted_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE deleted_at IS NULL AND (
  (bot = 'librarian' AND routine_key IN (
    'curate-the-market', 'urgent-market-insight', 'customer-themes', 'market-setup', 'size-the-market',
    'write-the-briefing'
  ))
  OR (bot = 'strategy-owner' AND routine_key = 'market-briefing')
);

-- The ready-made listening that handed what it kept to the Librarian for Market now posts it to Updates.
UPDATE automations SET
  name = CASE WHEN name = 'Market listening' THEN 'Listening' ELSE name END,
  flow = json_set(
    flow,
    '$.name', CASE WHEN json_extract(flow, '$.name') = 'Market listening' THEN 'Listening' ELSE json_extract(flow, '$.name') END,
    '$.steps', json('[{"id": "post", "type": "action", "do": "post_update", "args": {"text": "{{listening.text}}"}}]')
  )
WHERE json_valid(flow) AND json_extract(flow, '$.trigger.type') = 'listening'
  AND json_extract(flow, '$.steps[0].prompt') LIKE 'What listening kept for Market:%';

-- Market's own settings and each person's Market setup answers.
DELETE FROM registry_metadata WHERE key LIKE 'market.%' OR key = 'market-context';
DELETE FROM preferences WHERE key = 'librarian.market_setup';
