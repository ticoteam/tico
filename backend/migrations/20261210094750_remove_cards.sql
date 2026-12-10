-- Tico's built-in cards are gone (backend/cards.py, /api/v2/cards, `tico card`): an agent's sidebar pins Library pages
-- only. The cards, their pins (on a sidebar or at a retired place) and the card widgets saved with each sidebar go.
-- cards stays, emptied: 20261210042829_remove_growth_and_kpis.sql (pending beside this one) reads it, and pending
-- migrations run in any order. A later migration drops it.
DELETE FROM pins WHERE item LIKE 'card:%';
DELETE FROM cards;
UPDATE bot_task_tabs SET widgets = (
  SELECT json_group_array(json(value)) FROM (
    SELECT value FROM json_each(bot_task_tabs.widgets)
    WHERE json_type(value) = 'object' AND coalesce(json_extract(value, '$.id'), '') NOT LIKE 'card:%'
    ORDER BY key
  )
)
WHERE json_valid(widgets) AND json_type(widgets) = 'array' AND EXISTS (
  SELECT 1 FROM json_each(bot_task_tabs.widgets)
  WHERE json_type(value) = 'object' AND json_extract(value, '$.id') LIKE 'card:%'
);
