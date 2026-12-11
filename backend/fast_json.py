"""JSON answers encoded in the handler's own thread.

FastAPI turns a handler's dict or list into JSON by walking it with `jsonable_encoder` in pure Python, on the event
loop, and then `json.dumps`; for a page of 500 tasks that was about 100 ms during which no other request ran, health
checks and runner heartbeats included. A route's handler now answers its dicts and lists as a `JsonAnswer`: one
`json.dumps` (its C encoder, `jsonable_encoder` only for the values it cannot write itself), done in the thread pool for
a sync handler. orjson did this until its 3.13.0 advisories, which have no patched release; the answers are the same.
"""

import functools
import inspect
import json
import math
import types
import typing

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response


def dumps(content):
    try:
        return _dumps(content, jsonable_encoder)
    except (TypeError, ValueError):
        # A key json cannot write (a datetime), or NaN or infinity, which JSON cannot hold: made plain first, as the
        # encoder before orjson did, with each such number as null.
        return _dumps(_finite(jsonable_encoder(content)), None)


def _dumps(content, default):
    return json.dumps(content, default=default, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _finite(value):
    """`value` with NaN and infinity as None, the null orjson answered for them; only on the rare answer holding one."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    return value


def loads(raw):
    return json.loads(raw)


class JsonAnswer(JSONResponse):
    def render(self, content):
        return dumps(content)


def answering_json(endpoint, status_code=None):
    """`endpoint`, answering its dicts and lists as an JsonAnswer; its signature (FastAPI's parameters) and whether
    it is async stay the same. Streams and generators are left alone, as is any other answer.

    The wrapper holds nothing but the handler and the status, so one is kept on the handler per status: every app a
    process builds (tests build one per test) reuses it, rather than reading the handler's type hints again. Anything
    but a plain function (a bound method shares its function's attributes with every other instance's) gets a new one
    each time."""
    if inspect.isgeneratorfunction(endpoint) or inspect.isasyncgenfunction(endpoint):
        return endpoint
    if not isinstance(endpoint, types.FunctionType):
        return _answering_json(endpoint, status_code)
    owner, kept = endpoint.__dict__.get(_KEPT, (None, None))
    if owner is not endpoint:  # none yet, or one functools.wraps copied from the function this one wraps
        owner, kept = endpoint.__dict__[_KEPT] = (endpoint, {})
    run = kept.get(status_code)
    if run is None:
        run = kept[status_code] = _answering_json(endpoint, status_code)
        run.__dict__.pop(_KEPT, None)  # functools.wraps copied the handler's attributes, this one included
    return run


_KEPT = "__tico_answering_json__"


def _answering_json(endpoint, status_code):
    code = status_code or 200
    # A handler that takes FastAPI's `response: Response` sets headers (an ETag) or a status on it; FastAPI only
    # applies those to answers it builds itself, so they are carried over here.
    try:
        hints = typing.get_type_hints(endpoint)
    except Exception:
        hints = getattr(endpoint, "__annotations__", {})
    sub = next(
        (
            name
            for name, kind in hints.items()
            if name != "return" and isinstance(kind, type) and issubclass(kind, Response)
        ),
        None,
    )

    def answer(out, kwargs):
        if not isinstance(out, (dict, list)):
            return out
        given = kwargs.get(sub) if sub else None
        response = JsonAnswer(out, status_code=(given.status_code if given is not None and given.status_code else code))
        if given is not None:
            response.headers.raw.extend((k, v) for k, v in given.headers.raw if k != b"content-length")
        return response

    if inspect.iscoroutinefunction(endpoint):

        @functools.wraps(endpoint)
        async def run(*args, **kwargs):
            return answer(await endpoint(*args, **kwargs), kwargs)
    else:

        @functools.wraps(endpoint)
        def run(*args, **kwargs):
            return answer(endpoint(*args, **kwargs), kwargs)

    return run
