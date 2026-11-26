"""Usage events (backend/usage_events.py): a person's use of a measured feature is kept for the measure, a bot is
refused, and only listed event names are taken."""

from backend.tests.helpers.api import headers, setup_attempt
from backend.tests.helpers.openapi_v2 import conforms


def record(api, token="ana-test", **body):
    return api.post("/api/v2/usage-events", headers=headers(token), json=body)


def kept(api):
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT actor_id, name, surface FROM usage_events ORDER BY created_at, id").fetchall()
    return sorted(tuple(r) for r in rows)


def test_a_chat_window_opened_is_kept_for_its_person_and_surface(api):
    r = record(api, name="chat_window.opened", surface="web")
    assert r.status_code == 200, r.text
    assert record(api, "ben-test", name="chat_window.opened", surface="desktop").status_code == 200
    assert kept(api) == [("human:ana", "chat_window.opened", "web"), ("human:ben", "chat_window.opened", "desktop")]

    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    schema = document["paths"]["/api/v2/usage-events"]["post"]["responses"]["200"]["content"]["application/json"]
    assert conforms(r.json(), schema["schema"], document) is None


def test_a_bot_and_unlisted_events_are_refused(api):
    _, _, attempt = setup_attempt(api)  # a bot's own run
    r = record(api, attempt["token"], name="chat_window.opened", surface="web")
    assert r.status_code == 403 and r.json()["error"]["code"] == "identity", r.text
    assert record(api, name="anything.else", surface="web").status_code == 422
    assert record(api, name="chat_window.opened", surface="phone").status_code == 422
    assert kept(api) == []
