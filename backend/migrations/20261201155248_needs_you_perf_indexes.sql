-- Needs you's rows without a task read one person's at a time: their pending Confirm cards, newest first, within a day
-- (assistant.needs_cards); each card's own message in its chat by the card id its refs name, every card in one read;
-- the decisions the Goals page filed for them (goal_asks.asked_of); and the ❓ each was filed with, on its tasks and
-- for that person (goal_asks._filed_marks). Each is a seek on its index. Indexes only: no table change and no trigger.
CREATE INDEX IF NOT EXISTS assistant_actions_owner_status_created ON assistant_actions(owner, status, created_at DESC);
CREATE INDEX IF NOT EXISTS messages_refs_action ON messages(json_extract(refs,'$.action'))
  WHERE json_extract(refs,'$.action') IS NOT NULL;
CREATE INDEX IF NOT EXISTS goal_asks_owner_kind_created ON goal_asks(owner, kind, created_at);
CREATE INDEX IF NOT EXISTS question_marks_task_person ON question_marks(task_id, person_id);
