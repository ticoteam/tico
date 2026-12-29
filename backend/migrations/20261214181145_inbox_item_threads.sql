-- Links an Inbox item per owner to at most one internal Team side chat and tracks its delegation ("With others") state.
CREATE TABLE inbox_item_threads (
    id TEXT PRIMARY KEY,
    owner_actor TEXT NOT NULL,
    item_ref TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    passed_at TEXT,
    passed_to TEXT NOT NULL DEFAULT '[]',
    handed_back_at TEXT,
    handed_back_by TEXT,
    task_ids TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (owner_actor, item_ref)
);
CREATE INDEX inbox_item_threads_thread ON inbox_item_threads(thread_id);
CREATE INDEX inbox_item_threads_owner_passed ON inbox_item_threads(owner_actor, passed_at) WHERE passed_at IS NOT NULL;
