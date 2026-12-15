-- The page where an endpoint's guests book. Tico has no public booking page of its own, so the team keeps the address
-- here and every teammate can copy it from the calendar.
ALTER TABLE availability_endpoints ADD COLUMN booking_url TEXT NOT NULL DEFAULT '';
