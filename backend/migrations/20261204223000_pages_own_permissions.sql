-- Pre-migration pages keep own_permissions=0 (container-bounded, even when audience narrowed them).
-- New, converted, and explicitly saved/shared pages set own_permissions=1 and own their own permissions.
ALTER TABLE pages ADD COLUMN own_permissions INTEGER NOT NULL DEFAULT 0 CHECK(own_permissions IN (0, 1));
