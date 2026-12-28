ALTER TABLE launches ADD COLUMN requested_at INTEGER;
ALTER TABLE launches ADD COLUMN seen INTEGER NOT NULL DEFAULT 0;
ALTER TABLE launches ADD COLUMN failed_at INTEGER;
ALTER TABLE launches ADD COLUMN estimate INTEGER NOT NULL DEFAULT 0;
UPDATE launches SET estimate=charge;
DROP INDEX one_launch;
CREATE UNIQUE INDEX one_launch ON launches(work) WHERE state NOT IN ('refused','stopped');
CREATE INDEX active_launches ON launches(provider) WHERE state NOT IN ('refused','stopped');
CREATE INDEX failed_boots ON launches(pool,entry,failed_at) WHERE failed_at IS NOT NULL;
ALTER TABLE work ADD COLUMN rental TEXT;
UPDATE work SET rental=(SELECT request FROM launches WHERE launches.work=work.id AND state NOT IN ('refused','stopped'));
ALTER TABLE work ADD COLUMN polled_at INTEGER;
CREATE INDEX queue_order ON work(json_extract(payload,'$.pool_id'),json_extract(payload,'$.queued_at'),id)
 WHERE state='waiting';
