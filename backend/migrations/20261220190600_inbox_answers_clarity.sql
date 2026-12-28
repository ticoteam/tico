-- Keep Decide's optional clarity choice alongside the ranking answers in inbox_answers.
ALTER TABLE inbox_answers ADD COLUMN clarity TEXT;
ALTER TABLE inbox_answers ADD COLUMN clarity_confidence REAL;
