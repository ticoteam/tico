"""JSON answers by the json module (backend/fast_json.py), off the event loop: the same JSON as before, and FastAPI still
sees the same handler."""

import asyncio
import inspect
import json
import subprocess
import sys
from datetime import datetime, timezone

from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel

from backend import fast_json


class Item(BaseModel):
    id: str
    tags: list[str]


def test_dumps_matches_the_old_encoder():
    content = {
        "tasks": [{"id": "t1", "title": "Naïve café ✓", "n": 3, "ok": True, "none": None, "f": 1.5}],
        "when": datetime(2026, 10, 6, 17, 0, tzinfo=timezone.utc),
        "labels": {"b", "a"},
        7: "int key",
        "model": Item(id="i1", tags=["x"]),
    }
    old = json.loads(json.dumps(jsonable_encoder(content), ensure_ascii=False))
    new = json.loads(fast_json.dumps(content))
    assert sorted(new.pop("labels")) == sorted(old.pop("labels"))
    assert new == old


def test_answers_are_compact_utf8_with_big_ints_and_keys_of_any_type():
    when = datetime(2026, 10, 6, 17, 0, tzinfo=timezone.utc)
    assert fast_json.dumps({"t": "Naïve ✓", "big": 2**70, 7: [1.5, None]}) == (
        '{"t":"Naïve ✓","big":1180591620717411303424,"7":[1.5,null]}'.encode()
    )
    assert fast_json.dumps({when: 1}) == b'{"2026-10-06T17:00:00+00:00":1}'


def test_a_number_json_cannot_hold_answers_null():
    """NaN and infinity are not JSON (a browser's JSON.parse refuses them): they answer null, as orjson did."""
    content = {"at": float("nan"), "rows": [{"up": float("inf"), "down": -float("inf"), "n": 2.5}]}
    assert fast_json.dumps(content) == b'{"at":null,"rows":[{"up":null,"down":null,"n":2.5}]}'


def test_the_backend_runs_without_orjson():
    """orjson 3.13.0 carries advisories with no patched release, so the backend no longer imports it."""
    code = (
        "import sys; sys.modules['orjson'] = None\n"
        "from backend import fast_json, store, task_reads\n"
        "assert fast_json.loads(fast_json.dumps({'a': [1]})) == {'a': [1]}\n"
        "assert task_reads.etag({'b': 1, 'a': 2}) == task_reads.etag({'a': 2, 'b': 1})\n"
        "assert store.readiness_document(b'{\"ops\": true}')['bots']['ops']['ready'] is True\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]


def test_handlers_keep_their_signature_and_kind():
    def sync(request, tid: str, limit: int = 5):
        return {"tid": tid, "limit": limit}

    async def coro(tid: str):
        return [tid]

    def stream():
        yield b"x"

    wrapped = fast_json.answering_json(sync, 201)
    assert inspect.signature(wrapped) == inspect.signature(sync)
    out = wrapped(None, "t1")
    assert isinstance(out, fast_json.JsonAnswer) and out.status_code == 201
    assert json.loads(out.body) == {"tid": "t1", "limit": 5}
    async_wrapped = fast_json.answering_json(coro)
    assert inspect.iscoroutinefunction(async_wrapped)
    assert json.loads(asyncio.run(async_wrapped("t2")).body) == ["t2"]
    assert fast_json.answering_json(stream) is stream
    assert fast_json.answering_json(lambda: "text")() == "text"


def test_headers_set_on_fastapis_response_are_kept():
    from fastapi import Response

    def listing(response: Response):
        response.headers["ETag"] = '"v1"'
        return {"tasks": []}

    sub = Response()
    sub.status_code = None
    out = fast_json.answering_json(listing)(response=sub)
    assert out.headers["etag"] == '"v1"' and out.status_code == 200 and json.loads(out.body) == {"tasks": []}


def test_a_wrapper_of_a_handler_answers_through_itself_not_the_handler_it_wraps():
    """A handler's kept answering wrapper is its own: functools.wraps copies the attribute that keeps it."""
    import functools

    def inner():
        return {"from": "inner"}

    assert fast_json.answering_json(inner)().body == b'{"from":"inner"}'

    @functools.wraps(inner)
    def outer():
        return {"from": "outer"}

    assert fast_json.answering_json(outer)().body == b'{"from":"outer"}'
    assert fast_json.answering_json(inner) is fast_json.answering_json(inner)
