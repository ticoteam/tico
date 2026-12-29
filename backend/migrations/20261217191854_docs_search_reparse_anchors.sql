-- Section anchors now keep `_` and number repeated headings as GitHub does, and front matter is in no section:
-- the next start parses every live doc again (backend/docs.py ensure_schema).
UPDATE docs SET search_parse = NULL WHERE search_parse IS NOT NULL;
