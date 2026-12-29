"""Building a FastAPI app costs a test worker less from the second app on (the root conftest.py calls `install` when it loads).

A test app registers about 1,500 routes, and with its database copied (backend/tests/app_snapshots.py) that is nearly
all of a test's setup. Two parts of it repeat the same work for every app and are kept for the worker:

- Python's regex cache holds 512 patterns, so each app compiled every route's path pattern again (`re._MAXCACHE`).
- FastAPI's route analysis and field validators (pydantic TypeAdapters): route_memo.py here keeps them, keyed by
  value, and never one that names an app's own class or function (it would keep that app, its store and threads,
  alive). It is the only wrapper of FastAPI's ModelField: a second cache in front of it would only add a lookup.

A server builds one app, so none of this is in the product. Nothing about a request or its validation changes.
"""

import re

from backend.tests import route_memo


def adapter_key(field, _asdict=None):
    """The key route_memo keeps `field`'s validator under, or None when the field builds its own."""
    try:
        return route_memo.adapter_key(field.field_info, field.config)
    except route_memo.Uncacheable:
        return None


def install():
    """Keep regexes, route analysis and TypeAdapters for the worker."""
    re._MAXCACHE = max(getattr(re, "_MAXCACHE", 0), 8192)
    route_memo.install()
