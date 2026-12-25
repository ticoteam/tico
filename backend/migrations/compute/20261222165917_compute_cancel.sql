-- A cancellation can win a race with the first reserve on another connection.
CREATE TABLE cancelled (
    kind TEXT NOT NULL, work_id TEXT NOT NULL, generation INTEGER NOT NULL,
    PRIMARY KEY (kind, work_id, generation)
);
