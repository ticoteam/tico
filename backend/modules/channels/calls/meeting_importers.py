"""Which computer runs each meeting importer, and how each one is doing.

The owner turns an importer on in Settings and picks the enrolled computer that holds its
credentials. That computer's `python -m runner_support importers` job asks `GET /api/v2/runners/importers`
what to run (again at once on an `importers` hint: the runner's side jobs, runner-rs/src/sidejobs.rs) and reports through `POST /api/v2/imports/sources/{source}/status`. Credentials are never
stored here: they live in `secrets/<file>` on the computer (docs/meetings.md).
"""

import json
from typing import Literal

import anyio.to_thread
from fastapi import Request
from pydantic import Field

from backend import api_routing, events
from backend import models as M
from backend import runner_online
from backend.api_contract import api_v2, error
from backend.deps import Injected
from backend.fast_json import answering_json
from backend.store import H, Problem, encode

IMPORTERS = {
    "zoom": {
        "name": "Zoom",
        "file": "secrets/zoom.env",
        "keys": ["ZOOM_ACCOUNT_ID", "ZOOM_CLIENT_ID", "ZOOM_CLIENT_SECRET"],
        "interval": 600,
    },
    "google-meet": {
        "name": "Google Meet",
        "file": "secrets/google-meet.env",
        "keys": ["GOOGLE_MEET_USERS", "GOOGLE_SERVICE_ACCOUNT_FILE"],
        "interval": 600,
    },
    "granola": {
        "name": "Granola API key (Business/Enterprise)",
        "file": "secrets/granola.env",
        "keys": ["GRANOLA_API_KEY"],
        "interval": 300,
    },
}
RETIRED_IMPORTERS = {"fireflies"}
ERROR_TEXT = {
    "missing_credentials": "The credential file on that computer is missing or incomplete.",
    "auth_failed": "The tool refused the credential.",
    "forbidden": "The credential lacks a scope, or the account lacks a plan feature.",
    "rate_limited": "The tool asked to slow down; the importer retries on its own.",
    "unreachable": "The tool could not be reached from that computer.",
    "provider_error": "The tool returned an error.",
    "bad_response": "The tool returned something unreadable.",
    "hub_rejected": "This server refused an import.",
    "sync_error": "The sync failed; see the computer's importers log.",
}


class ImporterConfig(M.Contract):
    enabled: bool
    runner_id: str = Field(default="", max_length=80)


class ImporterHeartbeat(M.Contract):
    state: Literal["ok", "error"]
    imported: int = Field(default=0, ge=0, le=1_000_000)
    error_code: str = Field(default="", pattern=r"^[a-z_]{0,40}$")
    message: str = Field(default="", max_length=200)


def status_of(enabled, row, interval, now):
    if not enabled:
        return "off"
    if not row:
        return "waiting"
    if row["last_error"] and (not row["last_succeeded_at"] or row["last_error"] >= row["last_succeeded_at"]):
        return "error"
    if row["last_succeeded_at"] and row["last_succeeded_at"] >= H.shift(now, seconds=-(3 * interval + 300)):
        return "syncing"
    return "delayed"


def wire(app, importer):
    """The app's importer check (backend/imports.py: the runner a request comes from, refused unless it may run
    importers), kept where the routes are added."""
    app.state.meeting_importer = importer


def _eligible_operators(c, store, auth):
    return store.settings.processing_operators or (auth.owner_id(c),)


def _computers(c, store, auth):
    allowed = set(_eligible_operators(c, store, auth))
    return [
        {
            "id": r["id"],
            "label": r["label"],
            "platform": r["platform"] or "",
            "online": runner_online.is_online(r["last_seen_at"]),
            "last_seen_at": r["last_seen_at"],
        }
        for r in c.execute(
            "SELECT id,label,platform,last_seen_at,owner_id FROM runners_with_state "
            "WHERE revoked_at IS NULL ORDER BY label"
        )
        if r["owner_id"] in allowed
    ]


def _configured(c):
    return {r["source"]: dict(r) for r in c.execute("SELECT * FROM meeting_importers")}


router = api_routing.router()


@router.get(
    "/api/v2/meeting-importers",
    **api_v2(
        "Meetings",
        "listMeetingImporters",
        "The meeting importers, each with the computer that runs it and how it is doing; owner only",
        "MeetingImporterList",
        description="Every importer this server knows (Zoom, Google Meet, Granola), on or off, and the enrolled "
        "computers that may run them. Credentials never come back: `setup` says which file on the computer holds "
        "them (docs/meetings.md).",
        responses={"403": error("forbidden: only the owner manages meeting importers")},
    ),
)
def listing(request: Request, deps: Injected):
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    if who.role != "owner":
        raise Problem("forbidden", "Only the owner manages meeting importers", 403)
    with store.read() as c:
        machines = _computers(c, store, auth)
        labels = {m["id"]: m for m in machines}
        saved, now, rows = _configured(c), H.now(), []
        for source, spec in IMPORTERS.items():
            cfg = saved.get(source) or {}
            health = c.execute(
                "SELECT last_succeeded_at,last_error,detail FROM service_health WHERE service=?",
                ("recording:" + source,),
            ).fetchone()
            detail = json.loads(health["detail"] or "{}") if health else {}
            code = detail.get("error_code") or ""
            enabled = bool(cfg.get("enabled"))
            machine = labels.get(cfg.get("runner_id") or "")
            rows.append(
                {
                    "source": source,
                    "name": spec["name"],
                    "enabled": enabled,
                    "runner_id": cfg.get("runner_id") or "",
                    "runner_label": machine["label"] if machine else "",
                    "status": status_of(enabled, health, spec["interval"], now),
                    "last_succeeded_at": health["last_succeeded_at"] if health else None,
                    "last_attempt": detail.get("last_attempt"),
                    "last_import": detail.get("last_import"),
                    "imported_total": detail.get("imported_total", 0),
                    "error_code": code,
                    "error": (detail.get("message") or ERROR_TEXT.get(code, "")) if code else "",
                    "setup": {"file": spec["file"], "keys": spec["keys"], "doc": "docs/meetings.md#" + source},
                }
            )
        return {"importers": rows, "computers": machines}


@router.post(
    "/api/v2/meeting-importers/{source}",
    **api_v2(
        "Meetings",
        "configureMeetingImporter",
        "Turn a meeting importer on or off and choose the computer that runs it; owner only",
        "MeetingImporterSaved",
        parameters={"source": "The importer: zoom, google-meet or granola"},
        responses={
            "403": error("forbidden: only the owner manages meeting importers"),
            "404": error("not_found: no such importer"),
            "410": error("importer_retired: the importer is no longer available (it can still be turned off)"),
        },
    ),
)
def configure(request: Request, source: str, body: ImporterConfig, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    if who.role != "owner":
        raise Problem("forbidden", "Only the owner manages meeting importers", 403)
    if source not in IMPORTERS and source not in RETIRED_IMPORTERS:
        raise Problem("not_found", "No such importer", 404)
    if source in RETIRED_IMPORTERS and body.enabled:
        raise Problem("importer_retired", "This meeting importer is no longer available", 410)

    def work(c):
        runner_id = body.runner_id
        if body.enabled and runner_id not in {m["id"] for m in _computers(c, store, auth)}:
            raise Problem("validation", "Choose an enrolled computer that may run importers", 422)
        old = c.execute("SELECT enabled,runner_id FROM meeting_importers WHERE source=?", (source,)).fetchone()
        c.execute(
            "INSERT INTO meeting_importers(source,enabled,runner_id,updated_by,updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(source) DO UPDATE SET enabled=excluded.enabled,runner_id=excluded.runner_id,"
            "updated_by=excluded.updated_by,updated_at=excluded.updated_at",
            (source, int(body.enabled), runner_id or None, who.actor, H.now()),
        )
        if source not in RETIRED_IMPORTERS and (not old or (old["runner_id"] or "") != runner_id):
            # A different computer starts with a clean bill of health, not the last one's.
            c.execute("DELETE FROM service_health WHERE service=?", ("recording:" + source,))
        # The computer it left and the one it runs on now read `runners/importers` again at once; a save that moves
        # nothing (the same computer, or off either way) tells no one.
        was = (old["runner_id"] or "") if old and old["enabled"] else ""
        now = (runner_id or "") if body.enabled else ""
        if was != now:
            events.tell_runners(c, "importers", events.HINTED_RUNNERS, (was, now))
        H.event(c, who.actor, "meeting_importer.configured", source, {"enabled": body.enabled, "runner_id": runner_id})
        return {"ok": True}

    return mutate(request, body, work)


@router.get("/api/v2/runners/importers")
async def assigned(request: Request, deps: Injected):
    return await anyio.to_thread.run_sync(
        answering_json(_assigned), request, deps, limiter=request.app.state.runner_threads
    )


def _assigned(request: Request, deps: Injected):
    store = deps.store
    importer = request.app.state.meeting_importer
    with store.read() as c:
        runner = importer(c, request.state.identity)
        return {
            "importers": [
                {"source": r["source"]}
                for r in c.execute(
                    "SELECT source FROM meeting_importers WHERE enabled=1 AND runner_id=?", (runner["id"],)
                )
                if r["source"] in IMPORTERS
            ]
        }


@router.post("/api/v2/imports/sources/{source}/status")
def heartbeat(request: Request, source: str, body: ImporterHeartbeat, deps: Injected):
    mutate = deps.mutate
    importer = request.app.state.meeting_importer
    if source not in IMPORTERS and source not in RETIRED_IMPORTERS:
        raise Problem("not_found", "No such importer", 404)

    def work(c):
        importer(c, request.state.identity)
        if source in RETIRED_IMPORTERS:
            # Old runners may finish an in-flight pass; authorize before acknowledging it.
            return {"ok": True}
        old = c.execute("SELECT detail FROM service_health WHERE service=?", ("recording:" + source,)).fetchone()
        detail = json.loads(old[0]) if old else {}
        detail.update(last_attempt=H.now())
        if body.imported:
            detail.update(last_import=H.now(), imported_total=detail.get("imported_total", 0) + body.imported)
        if body.state == "ok":
            detail.update(error_code="", message="")
            c.execute(
                "INSERT INTO service_health(service,last_succeeded_at,last_error,detail) VALUES(?,?,NULL,?) "
                "ON CONFLICT(service) DO UPDATE SET last_succeeded_at=excluded.last_succeeded_at,last_error=NULL,"
                "detail=excluded.detail",
                ("recording:" + source, H.now(), encode(detail)),
            )
        else:
            detail.update(error_code=body.error_code or "sync_error", message=body.message)
            c.execute(
                "INSERT INTO service_health(service,last_succeeded_at,last_error,detail) VALUES(?,NULL,?,?) "
                "ON CONFLICT(service) DO UPDATE SET last_error=excluded.last_error,"
                "detail=excluded.detail",
                ("recording:" + source, H.now(), encode(detail)),
            )
        return {"ok": True}

    return mutate(request, body, work)
