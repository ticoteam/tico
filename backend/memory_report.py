"""A computer's memory report (`POST /api/v2/bots/{bot}/memory/report`), kept only so older runners never fail.

A bot's memory is its repository: git holds every change to `memory/` and `knowledge/`, and nothing on the server
keeps a second copy. Runners up to v0.6.584 still report each memory commit; the route reads nothing and
stores nothing. It can go once the server is more than `MAX_RUNNER_LAG` releases past the last runner that reports
(docs/runner-wire-contract.md). It answers `{"recorded": 0}` rather than an empty 204 because those runners parse
every success as JSON and log anything else as a failed report (runner-rs/src/client.rs).
"""

from fastapi import Request

from . import api_routing
from .store import Problem

# The request guard's body cap for this route: a v0.6.0 runner sends whole memory documents in one report.
MAX_REPORT_BYTES = 64_000_000

router = api_routing.router()


@router.post("/api/v2/bots/{bot}/memory/report")
@api_routing.guarded(body_limit=api_routing.BodyLimit(MAX_REPORT_BYTES, roles=("runner",)))
def report(request: Request, bot: str):
    """Accept and drop a runner's memory report."""
    if request.state.identity.role != "runner":
        raise Problem("forbidden", "Only the computer running a bot reports its memory", 403)
    return {"recorded": 0}
