"""Demo finance: Tico's own books balance, show the previous full month and this month to date by default, and carry the
budgets, invoices, bills and rules the demo tells. The bookkeeper's books view is granted before the build, and its first
rule proposal waits for Ana's OK.

The demo is built early in a month. Finance reads its default month from its clock, so the test pins that clock to the
build's moment, as the demo is shown the day it is built. The checks live in helpers/demo_finance.py (CHECKS), and
test_demo_other_moments.py runs them again on a demo built mid-month in a later quarter.

The same build holds the Recruit section, as Ana sees it: the open seats on the chart, the applicants for the install crew
job, the cloud agent request in flight, and the seat filled from a template last week."""

from datetime import datetime, timezone

import sqlite3

import pytest
import time_machine
from fastapi.testclient import TestClient

from backend import cloud_agents
from backend.app import create_app
from backend.modules.demo import demo
from backend.tests.helpers.demo_finance import CHECKS

EARLY_MONTH = datetime(2026, 11, 2, 18, 30, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def book(tmp_path_factory):
    with time_machine.travel(EARLY_MONTH, tick=False):
        settings = demo.build(tmp_path_factory.mktemp("demo-finance"), now=EARLY_MONTH)
        yield settings, EARLY_MONTH


def owner_api(settings):
    client = TestClient(create_app(settings), base_url="http://127.0.0.1:8765")
    client.headers["Authorization"] = "Bearer " + settings.local_owner_token_file.read_text().strip()
    return client


def open_seats(api):
    return {seat["title"]: seat for seat in api.get("/api/v2/seats").json()["seats"]}


def _open_seats_sit_under_their_managers(built):
    with owner_api(built) as api:
        seats = open_seats(api)
        assert seats["Install Crew Coordinator"]["reports_to"] == "operations-manager"
        assert seats["Warranty Claims"]["reports_to"] == "success-manager"
        assert seats["Install Crew Coordinator"]["request_state"] == ""
        assert seats["Devin"]["reports_to"] == "product-manager"


def _applicants_are_open_recruiter_tasks_one_asking_ana_and_one_snoozed(built):
    with owner_api(built) as api:
        tasks = api.get("/api/v2/tasks", params={"owner": "bot:recruiter", "snoozed": "all", "limit": 100}).json()[
            "tasks"
        ]
        applicants = {
            task["title"].rsplit(": ", 1)[1]: task
            for task in tasks
            if task["title"].startswith("Applicant for Install Crew Coordinator")
        }
        assert sorted(applicants) == ["Jordan Park", "Luis Ortega", "Maya Osei", "Priya Nair"]
        assert {task["status"] for task in applicants.values()} == {"open"}
        inbox_threads = api.get("/api/v2/inbox", params={"lane": "threads", "limit": 100}).json()["items"]
        maya_items = [item for item in inbox_threads if item.get("task_id") == applicants["Maya Osei"]["id"]]
        assert len(maya_items) == 1 and maya_items[0]["mention"] is True
        assert applicants["Luis Ortega"]["snoozed"]


def _the_cloud_agent_request_is_in_flight_with_its_first_task(built):
    with owner_api(built) as api:
        agents = {agent["id"]: agent for agent in api.get("/api/v2/cloud-agents").json()["agents"]}
        assert set(agents) == {agent["id"] for agent in cloud_agents.AGENTS}
        assert {key for key, agent in agents.items() if agent["supported"]} == {"claude", "codex"}
        seat = open_seats(api)["Devin"]
        request = api.get(f"/api/v2/seats/{seat['id']}/request").json()
        assert request["agent"]["id"] == "devin"
        assert request["seat"]["request_state"] == "requested"
        assert [task["title"] for task in request["tasks"]] == [
            "Write a replay test for the scene that landed on the wrong window"
        ]


def _the_hire_last_week_closed_its_seat_and_kept_the_bot(built):
    with sqlite3.connect(built.db_path) as db:
        seat = db.execute("SELECT closed_at, filled_by FROM seats WHERE title='Creator Partnerships'").fetchone()
    assert seat[0] and seat[1] == "creators"
    with owner_api(built) as api:
        assert api.get("/api/v2/bots/creators").status_code == 200
        assert "Creator Partnerships" not in open_seats(api)


RECRUIT_STORY = (
    _open_seats_sit_under_their_managers,
    _applicants_are_open_recruiter_tasks_one_asking_ana_and_one_snoozed,
    _the_cloud_agent_request_is_in_flight_with_its_first_task,
    _the_hire_last_week_closed_its_seat_and_kept_the_bot,
)


def test_the_demo_finance_and_recruit_tell_their_story(book, subtests):
    """One build (the book) for every check, in one test so a parallel run builds it once on one worker: the finance
    checks (helpers/demo_finance.py CHECKS) and then the recruit checks, each as its own subtest named for its check."""
    for check in CHECKS:
        with subtests.test(check.__name__):
            check(book)
    built, _ = book
    for check in RECRUIT_STORY:
        with subtests.test(check.__name__):
            check(built)
