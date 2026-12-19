-- A person's undo of a clear on an Inbox item (backend/inbox_marks.py): the item's version when they brought it back.
-- While the item is still that version, no rule hides it and no cleaner clears it again (inbox_rank.held).
ALTER TABLE inbox_marks ADD COLUMN kept_version TEXT;
