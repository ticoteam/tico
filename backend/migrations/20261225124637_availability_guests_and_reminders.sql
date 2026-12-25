-- Who else is invited to a booking, and the caller's own page where its guest moves or cancels it.
ALTER TABLE availability_bookings ADD COLUMN guests TEXT NOT NULL DEFAULT '[]';
ALTER TABLE availability_bookings ADD COLUMN manage_url TEXT NOT NULL DEFAULT '';
-- One row for each reminder a booking has had, so none goes twice; `sent_id` is its outbound action, '' when it had none.
CREATE TABLE availability_reminders(
  booking_id TEXT NOT NULL REFERENCES availability_bookings(id),
  channel TEXT NOT NULL CHECK (channel IN ('email','sms')),
  minutes_before INTEGER NOT NULL,
  sent_id TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  PRIMARY KEY(booking_id, channel, minutes_before)
);
