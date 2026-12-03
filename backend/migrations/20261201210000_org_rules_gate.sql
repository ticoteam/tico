-- P0.4: admission gate JSON table keyed by org_rules.id (0 new rule statuses, order-independent migration).
CREATE TABLE IF NOT EXISTS org_rule_gates (
    rule_id TEXT PRIMARY KEY REFERENCES org_rules(id) ON DELETE CASCADE,
    gate TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
