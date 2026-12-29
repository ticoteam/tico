"""Tells a caller of a deprecated public operation that it will go: `Deprecation` (RFC 9745, the day it became
deprecated) and, once it has a last day, `Sunset` (RFC 8594) on its answers.

What is deprecated is read once, from the routes' own declarations (backend/api_contract.py), so a route says it in one
place and the document (backend/openapi_v2.py) and the headers agree.
"""

import datetime
from email.utils import format_datetime

from starlette.datastructures import MutableHeaders

from .api_contract import DEPRECATED_AT, MARK, SUNSET


def _day(text):
    """00:00 UTC of a YYYY-MM-DD day."""
    return datetime.datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=datetime.UTC)


def headers_of(route):
    """The headers of a route's answers; empty unless it is public and deprecated. `openapi_v2 --check` holds every
    deprecated operation to its DEPRECATED_AT."""
    extra = getattr(route, "openapi_extra", None) or {}
    if MARK not in extra or not getattr(route, "deprecated", None):
        return {}
    # A Structured Fields Date (RFC 9651): `@` and Unix seconds.
    found = {"Deprecation": "@%d" % _day(extra[DEPRECATED_AT]).timestamp()}
    if SUNSET in extra:
        found["Sunset"] = format_datetime(_day(extra[SUNSET]), usegmt=True)
    return found


class DeprecationHeaders:
    """Pure ASGI middleware, built when the app starts serving, after its routes are in place. An answer given before
    a route was found (a sign-in refusal) carries no header: it is not about the operation."""

    def __init__(self, app, *, routes):
        self.app = app
        # The route is kept beside its headers, so its id stays its own.
        self.deprecated = {id(route): (route, headers) for route in routes.routes if (headers := headers_of(route))}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.deprecated:
            return await self.app(scope, receive, send)

        async def marked(message):
            if message["type"] == "http.response.start":
                _, headers = self.deprecated.get(id(scope.get("route")), (None, {}))
                if headers:
                    MutableHeaders(scope=message).update(headers)
            await send(message)

        await self.app(scope, receive, marked)
