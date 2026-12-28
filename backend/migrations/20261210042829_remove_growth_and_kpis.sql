-- Growth and KPIs are gone (backend/modules/growth, backend/kpis.py, backend/botkpis.py): their tables, the KPI
-- suggestions, a bet's KPI wrong-if, the KPI cards and their pins, the sources' signing secrets in the vault, and the
-- KPI column on check-ins and proposals go with them. No table, view or trigger in the baseline names these tables, so
-- they drop in any order.
DELETE FROM goal_proposals WHERE kind IN ('goal_kpi', 'kpi_definition', 'kpi_target') OR kpi_id IS NOT NULL;
ALTER TABLE goal_proposals DROP COLUMN kpi_id;
ALTER TABLE goal_checkins DROP COLUMN kpi_id;
UPDATE strategy_bets SET wrong_if = NULL WHERE json_valid(wrong_if) AND json_extract(wrong_if, '$.kind') = 'kpi';
DELETE FROM pins WHERE item IN (SELECT 'card:' || id FROM cards WHERE template = 'kpi');
DELETE FROM cards WHERE template = 'kpi';
DROP TABLE IF EXISTS goal_kpis;
DROP TABLE IF EXISTS kpi_readings;
DROP TABLE IF EXISTS kpi_definitions;
DROP TABLE IF EXISTS kpis;
DROP TABLE IF EXISTS growth_alert_state;
DROP TABLE IF EXISTS growth_crossings;
DROP TABLE IF EXISTS growth_view_reads;
DROP TABLE IF EXISTS growth_line_uses;
DROP TABLE IF EXISTS growth_computed_choices;
DROP TABLE IF EXISTS growth_cohort_rows;
DROP TABLE IF EXISTS growth_cohorts;
DROP TABLE IF EXISTS growth_costs;
DROP TABLE IF EXISTS growth_customer_loads;
DROP TABLE IF EXISTS growth_customers;
DROP TABLE IF EXISTS growth_segments;
DROP TABLE IF EXISTS growth_origins;
DROP TABLE IF EXISTS growth_sync_runs;
DROP TABLE IF EXISTS growth_source_secrets;
DROP TABLE IF EXISTS growth_channels;
DROP TABLE IF EXISTS growth_settings;
DROP TABLE IF EXISTS growth_setup;
DROP TABLE IF EXISTS gtm_sources;
DELETE FROM credentials WHERE kind = 'service' AND id LIKE 'growth-source-%';
-- The Strategy Owner's KPI pass routine goes with the KPIs it logged.
UPDATE automations SET enabled = 0, deleted_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE owner_id = 'bot:strategy-owner' AND deleted_at IS NULL AND json_valid(flow)
  AND json_extract(flow, '$.source.kind') = 'routine' AND json_extract(flow, '$.source.id') = 'kpi-pass';
