-- A run's steps (turns.STEP_EVENTS) and its tool events (run_view) without reading the reply's streamed text, most of a
-- run's rows. The WHERE is turns.STEP_EVENTS term for term; `kind='tool'` stands alone in it so that a query for tool
-- events alone may use the index too. A payload that is not JSON is no thought: it must fail neither this build nor a
-- later rewrite of the row (credential_cards.redact_value).
CREATE INDEX IF NOT EXISTS attempt_events_steps ON attempt_events(attempt_id, seq)
  WHERE kind='tool' OR kind='message' OR kind='error' OR (kind='delta' AND
    CASE WHEN json_valid(payload) THEN json_extract(payload,'$.delta_kind') END='thought');
