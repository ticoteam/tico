"""clients/provider_values.py: what a meeting tool's dates and participants become before they reach the hub."""

from datetime import datetime, timezone

from clients.provider_values import moment, people


def test_epoch_seconds_milliseconds_and_iso_dates_are_utc_moments():
    when = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
    assert moment(when.timestamp()) == moment(when.timestamp() * 1000) == moment("2026-11-30T09:00:00Z") == when
    assert moment("2026-11-30T09:00:00") == when  # no zone named: UTC
    assert moment(10**20, default="none") == "none" and moment("soon", default="none") == "none"
    assert moment(True, default="none") == "none"


def test_participants_are_unique_by_email_and_capped():
    assert people(("Ana", "ANA@acme.example"), "ana@acme.example", ("Bo", "not an email"), "") == [
        {"name": "Ana", "email": "ana@acme.example"},
        "Bo",
    ]
    assert len(people(*(f"p{i}@acme.example" for i in range(150)))) == 100
