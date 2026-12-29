-- One update kind, one request and one update per author and day. An author with two open requests on one day (a
-- daily and a weekly) keeps one; the other closes skipped, so rewriting the open ones to `update` never collides. A
-- `sent` request beats a `queued` one (its job is live and settles against it), then the lower rank, then the lower id.
-- Closed requests and posted updates keep their old kind: they are history.
UPDATE update_queue SET state = 'skipped', reason = 'merged into unified update',
  done_at = coalesce(done_at, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
WHERE state IN ('queued', 'sent') AND EXISTS (
  SELECT 1 FROM update_queue k WHERE k.bot = update_queue.bot AND k.day = update_queue.day
    AND k.state IN ('queued', 'sent')
    AND ((k.state = 'sent') > (update_queue.state = 'sent')
      OR ((k.state = 'sent') = (update_queue.state = 'sent')
        AND (k.rank < update_queue.rank OR (k.rank = update_queue.rank AND k.id < update_queue.id)))));
UPDATE update_queue SET kind = 'update' WHERE state IN ('queued', 'sent');
CREATE UNIQUE INDEX IF NOT EXISTS updates_one_per_day ON updates(bot, day) WHERE kind = 'update';
CREATE UNIQUE INDEX IF NOT EXISTS update_queue_one_per_day ON update_queue(bot, day) WHERE kind = 'update';
