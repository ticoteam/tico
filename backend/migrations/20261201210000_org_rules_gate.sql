-- P0.4: nullable admission gate JSON column on org_rules (0 new rule statuses).
ALTER TABLE org_rules ADD COLUMN gate TEXT;
