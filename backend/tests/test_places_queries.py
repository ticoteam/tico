"""GET /api/v2/places/{place} reads its pinned pages in batches, so the statements it takes do not grow with how many
pins a place has."""

import contextlib

from backend.tests.helpers import api as T
from backend.tests.helpers.api_app import api_client
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend.tests.helpers.api import post
from backend.tests.helpers.pins import page, task


def place_statements(api, monkeypatch, path, token="ana-test"):
    """GET `path` as `token`: the body, and the statements it took. Each request starts from cold roster and row
    caches, as a poll from a new process would."""
    from backend.tests.helpers.statement_scope import measuring, recorder

    store, seen = api.app.state.store, []
    store.roster_rows = {}
    store.row_cache = type(store.row_cache)()

    def traced(opened):
        @contextlib.contextmanager
        def borrowed(*args, **kwargs):
            with opened(*args, **kwargs) as c:
                c.set_trace_callback(recorder(seen))
                try:
                    yield c
                finally:
                    c.set_trace_callback(None)

        return borrowed

    with monkeypatch.context() as patched:
        for name in ("read", "read_transaction", "transaction"):
            patched.setattr(store, name, traced(getattr(store, name)))
        with measuring(seen):
            response = api.get("/api/v2/places/" + path, headers=T.headers(token))
    assert response.status_code == 200, response.text
    return response.json(), len(seen)


def fill(api, count):
    """`count` more pages pinned to the ops bot's sidebar, read by the owner. A place holds 60 pins (PLACE_MAX)."""
    for k in range(count):
        task(api, "bot:ops", f"Ops work {k}")
        fid = page(api, "ops", f"Weekly numbers {k}")
        post(api, "pins", {"place": "bot:ops", "item": "page:" + fid})


def test_a_sidebar_takes_the_same_statements_however_many_pins_it_shows(tmp_path, monkeypatch):
    counted = {}
    for name, count in (("small", 1), ("big", 4)):
        (tmp_path / name).mkdir()
        install = api_client(tmp_path / name, None)
        api = next(install)
        try:
            fill(api, count)
            body, counted[name] = place_statements(api, monkeypatch, "bot:ops")
            assert len(body["pins"]) == count, len(body["pins"])
        finally:
            install.close()
    few, many = counted["small"], counted["big"]
    assert few > 0 and many > 0, (few, many)
    assert many - few <= 4, (
        f"GET /api/v2/places/bot:ops takes {many} statements with 4 pins against {few} with 1: a read "
        "runs once per pin again instead of once for the whole place. Batch it (see pins.prime_pins)."
    )
