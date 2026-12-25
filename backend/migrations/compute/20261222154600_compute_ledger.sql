-- Private compute.sqlite schema. The hub only applies migrations directly in the parent folder.
CREATE TABLE work(
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, work_id TEXT NOT NULL, generation INTEGER NOT NULL,
 payload TEXT NOT NULL, state TEXT NOT NULL, runner TEXT, epoch TEXT, expires INTEGER, execution TEXT,
 cpu INTEGER NOT NULL, memory INTEGER NOT NULL, disk INTEGER NOT NULL,
 UNIQUE(kind, work_id, generation));
CREATE UNIQUE INDEX active_work ON work(kind,work_id)
 WHERE state NOT IN ('released','expired');
CREATE INDEX capacity ON work(runner,state);
CREATE INDEX deadlines ON work(expires) WHERE state IN ('held','confirmed');
CREATE TABLE operations(
 work TEXT, op_id TEXT, action TEXT, payload TEXT, PRIMARY KEY(work,op_id));
CREATE TABLE launches(
 request TEXT PRIMARY KEY, work TEXT NOT NULL, pool TEXT NOT NULL, entry TEXT NOT NULL,
 provider TEXT NOT NULL, machine TEXT, state TEXT NOT NULL, day INTEGER NOT NULL, charge INTEGER NOT NULL,
 refusal TEXT);
CREATE UNIQUE INDEX one_launch ON launches(work) WHERE state!='refused';
CREATE INDEX launches_by_work ON launches(work);
CREATE INDEX open_launches ON launches(pool,entry) WHERE state NOT IN ('refused','stopped');
CREATE INDEX budget ON launches(pool,entry,day) WHERE state='stopped';
