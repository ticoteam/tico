-- GET /api/v2/audit for anyone but the owner reads their own rows, newest first: with no actor index it scanned the
-- whole table and sorted it (37 s on a 1.2M-row log). Its own release: the build reads the whole audit_log at startup.
CREATE INDEX IF NOT EXISTS audit_log_actor ON audit_log(actor, created_at);
