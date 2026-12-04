"""The route spellings after the v0.2.21 rename layer went: the canonical path answers; the one old spelling runners at
the release floor still call (`/api/v2/onboarding`, backend/openapi_v2.py KEPT_SPELLINGS) answers the same handler,
marked deprecated; every other old spelling is gone."""

import pytest
from fastapi.routing import APIRoute

from backend import openapi_v2
from backend.tests.helpers.api import headers  # noqa: F401  (the api fixture)

VOLATILE = ("checked", "routes", "since", "actor_name", "actors")  # a clock, timings, display names

REMOVED = [
    "/api/v2/inbox",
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
    "/api/v2/getting-started",
    "/api/v2/integrations/{service}/queries",
    "/api/v2/access/people/{pid}",
    "/api/v2/goal-proposals/{pid}/decide",
    "/api/v2/goal-proposals/turned-down",
    "/api/v2/runners/{rid}/inbox-only",
]


def _strip(body):
    return {k: v for k, v in body.items() if k not in VOLATILE} if isinstance(body, dict) else body


def test_the_kept_spelling_is_the_same_route_marked_deprecated(api):
    routes = {route.path: route for route in api.app.routes if isinstance(route, APIRoute) and "GET" in route.methods}
    for new, olds in openapi_v2.KEPT_SPELLINGS.items():
        for old in olds:
            assert routes[old].endpoint is routes[new].endpoint
            assert routes[old].deprecated and not routes[new].deprecated


@pytest.mark.parametrize("path", REMOVED)
def test_a_removed_spelling_is_no_route(api, path):
    assert not any(route.path == path for route in api.app.routes)


def test_the_kept_read_answers_what_its_canonical_path_does(api):
    fresh, stale = api.get("/api/v2/setup", headers=headers()), api.get("/api/v2/onboarding", headers=headers())
    assert fresh.status_code == stale.status_code == 200, (fresh.text, stale.text)
    assert _strip(fresh.json()) == _strip(stale.json())


def test_the_merged_routes_answer_their_new_spellings(api):
    assert api.get("/api/v2/messages?unread=1", headers=headers()).status_code == 200
    assert api.get("/api/v2/messages?unread=0", headers=headers()).status_code == 422
    assert api.get("/api/v2/archives", headers=headers()).status_code == 200
    assert api.get("/api/v2/archives?source=missing", headers=headers()).status_code == 404
    assert api.get("/api/v2/health/issues", headers=headers()).status_code == 200
    assert api.get("/api/humans", headers=headers()).status_code == 200
