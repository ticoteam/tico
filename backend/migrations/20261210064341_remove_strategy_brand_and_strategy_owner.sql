-- Strategy and Brand are gone (their pages, `tico strategy`, `tico brand`) and so is the Strategy Owner. Goals stay:
-- their owners, tree, check-ins and wording/flag/why proposals are kept. Strategy's and Brand's own data goes:
-- their tables and setup triggers, a goal's bet, their drafts in goal_proposals, the goal asks, the Strategy Owner's
-- routines and schedules, and their settings. Their history rows stay: history_events is append-only.
DROP TRIGGER IF EXISTS changes_setup_strategy_insert;
DROP TRIGGER IF EXISTS changes_setup_strategy_update;
DROP TRIGGER IF EXISTS changes_setup_brand_draft_insert;
DROP TRIGGER IF EXISTS changes_setup_brand_draft_update;
DROP TRIGGER IF EXISTS changes_setup_brand_versions_insert;

DROP INDEX IF EXISTS goal_asks_task;
DROP INDEX IF EXISTS goal_asks_owner_kind_created;
DROP INDEX IF EXISTS strategy_actions_created;
DROP INDEX IF EXISTS strategy_versions_draft;
DROP INDEX IF EXISTS lens_runs_created;
DROP INDEX IF EXISTS goals_bet;

DROP TABLE IF EXISTS goal_asks;
DROP TABLE IF EXISTS lens_runs;
DROP TABLE IF EXISTS strategy_actions;
DROP TABLE IF EXISTS strategy_versions;
-- strategy_bets stays, emptied: 20261210054222_remove_market.sql (pending beside this one) updates it, and pending
-- migrations run in any order. A later migration drops it.
DELETE FROM strategy_bets;
DROP TABLE IF EXISTS brand_versions;
DROP TABLE IF EXISTS brand_drafts;

ALTER TABLE goals DROP COLUMN bet_id;

-- Strategy and Brand drafts waiting for a decision; goal wording, flags and whys stay.
DELETE FROM goal_proposals WHERE kind IN ('strategy_draft', 'strategy_realign', 'brand_draft');

-- The Strategy Owner is archived; its routines (the KPI pass among them) and schedules stop.
UPDATE automations SET enabled = 0, deleted_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE deleted_at IS NULL AND (
  (json_valid(flow) AND json_extract(flow, '$.source.id') LIKE 'strategy-owner:%')
  OR owner_id IN (SELECT 'bot:' || id FROM bots WHERE slug = 'strategy-owner')
);
UPDATE schedules SET deleted_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE deleted_at IS NULL AND bot = 'strategy-owner';
UPDATE bots SET state = 'archived' WHERE slug = 'strategy-owner';

-- Strategy's and Brand's settings, the hourly goal asks' timing, and each person's "hide the Strategy Owner".
DELETE FROM registry_metadata WHERE key = 'strategy-bot' OR key LIKE 'strategy.%' OR key LIKE 'brand.%';
UPDATE registry_metadata SET value = json_remove(value, '$.kpi_asks')
WHERE key = 'system_routines' AND json_valid(value) AND json_type(value, '$.kpi_asks') IS NOT NULL;
DELETE FROM preferences WHERE key = 'chart.hide_strategy_bot';
