"""Idempotent startup work that runs beside the serving server, in order."""

import os
import sqlite3
import time
from contextlib import ExitStack, contextmanager

# Shutdown waits for the start jobs (app.py), so a database that stays busy ends the wait: the job is captured.
ADMISSION_WAIT = 120
# Delay background start jobs past the immediate restart burst; TICO_START_JOBS=inline skips this wait.
START_DELAY = 20.0


def _wait_delay(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


@contextmanager
def _transaction(store):
    # A request can answer busy and be retried by its client; a start job has no client to retry it.
    # Retry admission only: once the job starts, its errors must still be captured without replaying its work.
    deadline = time.monotonic() + ADMISSION_WAIT
    with ExitStack() as stack:
        while True:
            try:
                c = stack.enter_context(store.transaction())
                break
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                busy = code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or str(exc) == "database is locked"
                if not busy or time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        yield c


def run(store, onboarding, telemetry, vault=None, *, delay=None):
    """Each job has its own transaction; a failure is captured and the next job still runs. `vault` (the app's) reads
    stored keys for the jobs that need a value."""
    if delay is None:
        delay = 0.0 if os.environ.get("TICO_START_JOBS") == "inline" else START_DELAY
    if delay > 0:
        _wait_delay(delay)
    settings = store.settings
    # The onboarding brief `cell add --brief` staged beside the database, kept for setup first: the company is built
    # from it when setup completes (backend/setup_brief_apply.py). Only a start that finds the file opens a write.
    from . import setup_brief_apply

    staged = settings.db_path.parent / setup_brief_apply.STAGED
    if staged.exists():
        try:
            with _transaction(store) as c:
                setup_brief_apply.ingest(c, staged)
        except Exception as exc:  # noqa: BLE001 - one failed job must not prevent the remaining jobs
            telemetry.capture("setup_brief", exc)
    # A company from before the Librarian was built in gets it on update, once it can run it. Only an update
    # adds them; until this runs, a page shows the company as it was before the update.
    try:
        # What completes a company (the built-ins it can run, the Assistant's routines, General's manager, Agent Ops'
        # sweep): the same function the end of a first run calls. A failed step is captured and the next one runs.
        with _transaction(store) as c:
            onboarding.complete_company(c, failed=telemetry.capture)
    except Exception as exc:  # noqa: BLE001 - one failed job must not prevent the remaining jobs
        telemetry.capture("complete_company", exc)
    # Each person a live Connect Google grant or the active Workspace key covers has their own mailbox row, which the
    # server's mail watch reads (backend/gmail_watch.py due): one connected before connecting made a row gets it now.
    # Idempotent: an existing row, a stopped one included, is left as it is.
    try:
        from . import google_workspace

        with _transaction(store) as c:
            google_workspace.backfill_mailboxes(c)
    except Exception as exc:  # noqa: BLE001 - one failed job must not prevent the remaining jobs
        telemetry.capture("own_mailboxes", exc)
    # This release may contain merged pull requests attached to tasks: their links become shipped
    # (backend/github.py). It reads every pull request link, the slowest of these on a big company; a link
    # still shows merged until it runs.
    try:
        from .github import ship_deployed

        with _transaction(store) as c:
            ship_deployed(c, settings)
    except Exception as exc:  # noqa: BLE001 - one failed job must not prevent the remaining jobs
        telemetry.capture("github", exc)
    # Production runs another release: a bot's snooze in a stage that checks the release production runs (Product's
    # Validate) ends now, not at the clock time it guessed the release would land (task_engine.end_release_snoozes).
    try:
        from . import releases, task_engine

        with _transaction(store) as c:
            task_engine.end_release_snoozes(c, releases.version(), settings.release_repo)
    except Exception as exc:  # noqa: BLE001 - one failed job must not prevent the remaining jobs
        telemetry.capture("release_snoozes", exc)
    # A task that depends on another until released (a Validate task on its Engineering task) goes on, or its owner is
    # woken once, when the release this server runs holds that task's merged PRs (task_depends.on_release).
    try:
        from . import releases, task_depends

        with _transaction(store) as c:
            task_depends.on_release(c, releases.version(), settings.release_repo)
    except Exception as exc:  # noqa: BLE001 - one failed job must not prevent the remaining jobs
        telemetry.capture("depends_released", exc)
    # Tico's library skills are approved skills in the directory, installable by anyone (backend/skill_library.py):
    # one sha compare when this release changed none. TICO_SKILL_LIBRARY=off (the tests, conftest.py) skips it.
    if os.environ.get("TICO_SKILL_LIBRARY", "").strip().lower() != "off":
        try:
            from . import skill_library

            with _transaction(store) as c:
                skill_library.seed_company(c, settings)
        except Exception as exc:  # noqa: BLE001 - one failed job must not prevent the remaining jobs
            telemetry.capture("skill_library", exc)
    # Once: a stored key that is a tool's setting (a host, a region, a profile) becomes that setting, on a tool each of
    # its holders still gets it from (backend/tool_settings.py move_once). It reads values, so it needs the vault.
    if vault is not None:
        try:
            from . import tool_settings

            tool_settings.move_once(store, vault)
        except Exception as exc:  # noqa: BLE001 - one failed job must not prevent the remaining jobs
            telemetry.capture("tool_settings_move", exc)
        # Once: an id stored as a proxied tool's key (POSTHOG_PROJECT_ID, TWILIO_ACCOUNT_SID), which runs got as a proxy
        # token, becomes a setting or a key on a computer tool (backend/tool_settings.py repair_ids_once).
        try:
            from . import tool_settings

            tool_settings.repair_ids_once(store, vault)
        except Exception as exc:  # noqa: BLE001 - one failed job must not prevent the remaining jobs
            telemetry.capture("tool_settings_ids", exc)
        # Once, after the two above: each vendor account's tools become one tool with its template, every bot's run
        # environment kept as it was; login pairs go to the Tools Owner (backend/tool_templates.py group_once).
        try:
            from . import tool_templates

            tool_templates.group_once(store, vault)
        except Exception as exc:  # noqa: BLE001 - one failed job must not prevent the remaining jobs
            telemetry.capture("tool_templates_group", exc)
