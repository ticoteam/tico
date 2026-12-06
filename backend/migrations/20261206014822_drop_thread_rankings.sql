-- Nothing reads or writes Threads' Important levels any more: the Inbox ranks what waits on a person when it is read,
-- and keeps nothing of it.
DROP TABLE IF EXISTS thread_rankings;
