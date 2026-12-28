"""The route spellings after the v0.2.21 rename layer went: the canonical path answers and every old spelling is gone,
the six the v0.6.450 fleet called included (v0.6.458 moved its callers, and the runner floor is past it)."""

import pytest

from backend.tests.helpers.api import headers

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
    "/api/v2/getting-started",
    "/api/v2/onboarding",
    "/api/v2/access/people/{pid}",
    "/api/v2/goal-proposals/{pid}/decide",
    "/api/v2/goal-proposals/turned-down",
    "/api/v2/runners/{rid}/inbox-only",
]


@pytest.fixture(scope="module")
def routed(tmp_path_factory, api_database):
    """One app for the route table and the reads below, none of which writes."""
    from backend.tests.helpers.api_app import api_client

    yield from api_client(tmp_path_factory.mktemp("routes"), api_database)


@pytest.mark.parametrize("path", REMOVED)
def test_a_removed_spelling_is_no_route(routed, path):
    assert not any(route.path == path for route in routed.app.routes)


def test_the_merged_routes_answer_their_new_spellings(routed):
    assert routed.get("/api/v2/messages?unread=1", headers=headers()).status_code == 200
    assert routed.get("/api/v2/messages?unread=0", headers=headers()).status_code == 422
    assert routed.get("/api/v2/archives", headers=headers()).status_code == 200
    assert routed.get("/api/v2/archives?source=missing", headers=headers()).status_code == 404
    assert routed.get("/api/v2/health/issues", headers=headers()).status_code == 200
    assert routed.get("/api/humans", headers=headers()).status_code == 200


def test_social_sends_only_enter_through_the_outbound_gate(routed):
    for path in ("posts", "comments/post-1/reply", "reviews/reply", "conversations/conv-1/messages"):
        response = routed.post("/api/v2/social/" + path, headers=headers(), json={})
        assert response.status_code in {404, 405}
