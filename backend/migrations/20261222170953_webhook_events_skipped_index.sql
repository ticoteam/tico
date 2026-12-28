CREATE INDEX IF NOT EXISTS webhook_events_skipped ON webhook_events(created_at) WHERE skipped > 0;
