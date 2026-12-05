-- Starred flag on internal docs so written docs can appear in the Library Starred group.
ALTER TABLE docs ADD COLUMN starred INTEGER NOT NULL DEFAULT 0;
