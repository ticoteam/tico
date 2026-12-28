"""`tico availability ...` (clients/commands/availability.py): what each command line sends. The API is a stub."""

from urllib.parse import parse_qsl, urlsplit

import pytest

from clients import hubcli, remotecli
from clients.tico import Client


@pytest.fixture
def run(monkeypatch):
    sent = []

    def request(self, method, path, body=None, key=None, **more):
        url = urlsplit(path.removeprefix("/api/v2/"))
        sent.append((method, url.path, body, dict(parse_qsl(url.query))))
        return {}

    monkeypatch.setenv("HUB_API_URL", "https://tico.acme.example")
    monkeypatch.setattr(Client, "request", request)

    def go(*words):
        sent.clear()
        remotecli.run(hubcli.parser().parse_args(["availability", *words]))
        return sent[0]

    return go


def test_an_endpoint_is_made_with_its_rules_and_only_the_policy_given(run, tmp_path):
    rules = tmp_path / "rules.txt"
    rules.write_text("Hold anyone with 50 or more units.")
    method, path, body, _ = run(
        *("create", "demo", "--title", "Demo with {name}", "--host", "human:ana", "--host", "ben@acme.example"),
        *("--public", "--caller", "service:k1", "--rules-file", str(rules), "--minutes", "30"),
    )
    assert (method, path) == ("POST", "availability")
    assert body == {
        "slug": "demo",
        "title": "Demo with {name}",
        "hosts": ["human:ana", "ben@acme.example"],
        "public": True,
        "callers": ["service:k1"],
        "rules": "Hold anyone with 50 or more units.",
        "policy": {"minutes": 30},
    }


def test_an_update_sends_only_what_it_changes_and_every_switch_turns_back(run):
    assert run("update", "demo", "--private")[1:3] == ("availability/demo", {"public": False})
    assert run("update", "demo", "--archive")[2] == {"archived": True}
    assert run("update", "demo", "--restore")[2] == {"archived": False}
    assert run("update", "demo", "--no-meet")[2] == {"policy": {"add_meet": False}}
    assert run("update", "demo", "--meet")[2] == {"policy": {"add_meet": True}}
    assert run("update", "demo", "--per-person", "3")[2] == {"policy": {"per_person": 3}}
    assert run("update", "demo", "--caller", "", "--rules", "")[2] == {"callers": [], "rules": ""}


def test_an_endpoints_page_step_and_hours_are_set_and_taken_away(run):
    words = ("--booking-url", "https://acme.example/book", "--step", "60")
    sent = run("update", "demo", *words, "--hours", "mon,tue 09:00-17:00 America/Chicago")[2]
    hours = {"days": ["mon", "tue"], "starts": "09:00", "ends": "17:00", "time_zone": "America/Chicago"}
    assert sent == {"booking_url": "https://acme.example/book", "policy": {"step": 60, "hours": hours}}
    assert run("update", "demo", "--booking-url", "", "--step", "", "--hours", "")[2] == {
        "booking_url": "",
        "policy": {"step": None, "hours": None},
    }
    with pytest.raises(ValueError):
        run("update", "demo", "--hours", "09:00-17:00")


def test_set_times_sends_the_times_given_and_nothing_else_of_the_endpoint(run):
    method, path, body, _ = run(
        *("set-times", "demo", "--minutes", "30", "--step", "", "--buffer", "0", "--notice", "240"),
        *("--days-ahead", "7", "--hours", "mon,tue 09:00-17:00 America/Chicago"),
    )
    hours = {"days": ["mon", "tue"], "starts": "09:00", "ends": "17:00", "time_zone": "America/Chicago"}
    times = {"minutes": 30, "step": None, "buffer": 0, "min_notice_minutes": 240, "days_ahead": 7, "hours": hours}
    assert (method, path, body) == ("PATCH", "availability/demo", {"policy": times})
    assert run("set-times", "demo", "--hours", "")[2] == {"policy": {"hours": None}}
    with pytest.raises(ValueError):
        run("set-times", "demo")


def test_a_booking_carries_the_booker_the_answers_and_one_request_id_per_operation(run, monkeypatch):
    monkeypatch.setenv("HUB_OPERATION_ID", "op-12345678")
    words = ("book", "demo", "--start", "2026-12-01T18:00:00Z", "--email", "sam@shop.example", "--name", "Sam")
    method, path, body, _ = run(*words, "--answer", "company=Shop = Co")
    assert (method, path) == ("POST", "availability/demo/book")
    assert body["booker"] == {"email": "sam@shop.example", "name": "Sam"} and body["answers"] == {
        "company": "Shop = Co"
    }
    assert run(*words)[2]["request_id"] == body["request_id"]
    monkeypatch.setenv("HUB_OPERATION_ID", "op-87654321")
    assert run(*words)[2]["request_id"] != body["request_id"]


def test_the_owners_decisions_and_the_lists_go_to_their_own_routes(run):
    assert run("slots", "demo", "--from", "2026-12-01", "--days", "3")[1:] == (
        "availability/demo/slots",
        None,
        {"from": "2026-12-01", "days": "3"},
    )
    assert run("bookings", "demo", "--status", "held")[1:] == ("availability/demo/bookings", None, {"status": "held"})
    for word in ("approve", "retry"):
        assert run(word, "demo", "bk_1234567890")[:3] == (
            "POST",
            f"availability/demo/bookings/bk_1234567890/{word}",
            {},
        )
    assert run("decline", "demo", "bk_1234567890", "--reason", "No")[2] == {"reason": "No"}
    assert run("cancel", "demo", "bk_1234567890")[:3] == ("DELETE", "availability/demo/bookings/bk_1234567890", {})
