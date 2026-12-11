"""Helpers that other tests share, moved out of test_task_privacy_reads.py so they import no test file."""

from backend.tests.helpers.api import get
from backend.tests.helpers.sql import query as sql_query
from backend.tests.helpers.statement_scope import measuring, recorder


def sql(api, text, token="ana-test"):
    return sql_query(api, text, token=token)["rows"]


def traced_get(api, path, token):
    """The response to one GET and the number of SQL statements it ran on every pooled connection."""
    response, statements = traced(api, lambda: get(api, path, token))
    return response, len(statements)


def traced(api, request):
    """The result of `request()` and the SQL statements it ran on every pooled connection."""
    store = api.app.state.store
    statements, take, give = [], store._take, store._give

    def traced():
        c = take()
        c.set_trace_callback(recorder(statements))
        return c

    def untraced(c):
        c.set_trace_callback(None)
        give(c)

    store._take, store._give = traced, untraced
    try:
        with measuring(statements):
            result = request()
        return result, statements
    finally:
        store._take, store._give = take, give
