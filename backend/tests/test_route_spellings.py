"""The route spellings after the v0.2.21 rename layer went: the canonical path answers; the old spellings that
clients at the runner floor still call (backend/legacy_spellings.py) answer the same handler, marked deprecated; every other old spelling
is gone."""

import pytest
from fastapi.routing import APIRoute

from backend import legacy_spellings
from backend.tests.helpers.api import headers

VOLATILE = ("checked", "routes", "since", "actor_name", "actors")  # a clock, timings, display names

REMOVED = [
    "/api/v2/archive",
    "/api/v2/judge",
    "/api/v2/catalog",
    "/api/v2/onboarding/departments",
    "/api/v2/fleet/check",
    "/api/v2/tico/fleet",
    "/api/v2/ops/timing",
    "/api/v2/people/{pid}",
    "/api/v2/goal-proposals",
    "/api/v2/integrations",
    "/api/v2/runners/{rid}/restart",
    "/api/v2/runners/{rid}/logins",
    "/api/people",
    "/api/v2/integrations/{service}/queries",
]


@pytest.fixture(scope="module")
def routed(tmp_path_factory, api_database):
    """One app for the route table and the reads below, none of which writes."""
    from backend.tests.helpers.api_app import api_client

    yield from api_client(tmp_path_factory.mktemp("routes"), api_database)


def _strip(body):
    return {k: v for k, v in body.items() if k not in VOLATILE} if isinstance(body, dict) else body


@pytest.mark.parametrize("method,old,new", legacy_spellings.KEPT)
def test_a_kept_spelling_is_the_same_route_marked_deprecated(routed, method, old, new):
    routes = {
        (route.path, m): route for route in routed.app.routes if isinstance(route, APIRoute) for m in route.methods
    }
    canonical, kept = routes[(new, method)], routes[(old, method)]
    assert kept.endpoint is canonical.endpoint
    assert kept.deprecated and not canonical.deprecated


@pytest.mark.parametrize("path", REMOVED)
def test_a_removed_spelling_is_no_route(routed, path):
    assert not any(route.path == path for route in routed.app.routes)


@pytest.mark.parametrize(
    "old,new",
    [("/api/v2/getting-started", "/api/v2/setup/getting-started"), ("/api/v2/onboarding", "/api/v2/setup")],
)
def test_a_kept_read_answers_what_its_canonical_path_does(routed, old, new):
    fresh, stale = routed.get(new, headers=headers()), routed.get(old, headers=headers())
    assert fresh.status_code == stale.status_code == 200, (fresh.text, stale.text)
    assert _strip(fresh.json()) == _strip(stale.json())


def test_the_merged_routes_answer_their_new_spellings(routed):
    assert routed.get("/api/v2/messages?unread=1", headers=headers()).status_code == 200
    assert routed.get("/api/v2/messages?unread=0", headers=headers()).status_code == 422
    assert routed.get("/api/v2/archives", headers=headers()).status_code == 200
    assert routed.get("/api/v2/archives?source=missing", headers=headers()).status_code == 404
    assert routed.get("/api/v2/health/issues", headers=headers()).status_code == 200
    assert routed.get("/api/humans", headers=headers()).status_code == 200


def test_the_kept_spellings_map_to_their_canonical_paths():
    assert legacy_spellings.canonical("/api/v2/runners/r1/inbox-only") == "/api/v2/computers/r1/inbox-only"
    assert legacy_spellings.canonical("/api/v2/getting-started") == "/api/v2/setup/getting-started"
    assert legacy_spellings.canonical("/api/v2/goal-proposals/turned-down") == "/api/v2/proposals/turned-down"
    assert legacy_spellings.canonical("/api/v2/computers/r1/inbox-only") is None
    assert legacy_spellings.canonical("/api/v2/runners/r1/restart") is None
    assert legacy_spellings.legacy_of("/api/v2/setup") == ["/api/v2/onboarding"]
    assert legacy_spellings.legacy_of("/api/v2/humans/p1") == []
