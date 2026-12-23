"""Provider and gateway routes, and the system update route."""

from . import area_hooks
from .store import H
from fastapi.responses import JSONResponse
from . import models as M
from .store import Problem
from . import judge as decide
from . import providers as Providers
from fastapi import Request, Response
from . import cloud_access
from .execution import flag_cut
from clients import gateway as gateway_client
from . import gateway_connection
from . import gateway_page
from . import gateway_tiers
from . import paid_renders
from .api_answers.tasks import ShotsReconciled
from .api_contract import api_v2
from .auth import validate_identity
import hashlib
import hmac
import json
from . import model_login
from . import openrouter_key
from . import outbound_lane
from . import releases
import sqlite3
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from . import api_routing
from .deps import Injected

if TYPE_CHECKING:
    from .credentials import Vault
    from .observability import Observability


@dataclass(frozen=True)
class Services:
    updater_only: Callable[..., Any]
    data_slots: threading.BoundedSemaphore


def wire(app: Any, *, updater_only: Callable[..., Any], gateway_image_slots: int) -> None:
    outbound_lane.wire(app)
    app.state.image_slots = threading.BoundedSemaphore(gateway_image_slots)
    app.state.providers_routes_services = Services(
        updater_only=updater_only, data_slots=threading.BoundedSemaphore(gateway_image_slots)
    )


router = api_routing.router()


@router.post("/api/v2/system/update")
def system_update(request: Request, body: M.SystemUpdate, deps: Injected):
    store = deps.store
    services: Services = request.app.state.providers_routes_services
    who = request.state.identity
    services.updater_only(who, "updates the installation")
    result = releases.start(body.version)
    target = str(body.version).lstrip("v")
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        record = {"actor": who.actor, "from": releases.version(), "to": target}
        c.execute(
            "INSERT INTO registry_metadata VALUES('update-pending',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(record),),
        )
        H.event(c, who.actor, "system.update.started", target, {"from": record["from"], "to": target})
        flag_cut(c, "update", target)  # the runs it cuts resume after it (execution.cut_by_update)
    return result


def _providers_answer(request, c, record, settings):
    """The company's providers, and which provider answers Decide now (`decide`: its mode and a label, never a key)
    and whether the Assistant holds an OpenRouter key."""
    view = Providers.view(record, Providers.accepted(c))
    return {
        **view,
        "decide": decide.summary(request.app.state.judge, c, settings),
        "openrouter_connected": openrouter_key.connected(c, settings.assistant_bot),
    }


@router.get("/api/v2/providers")
def providers_view(request: Request, deps: Injected):
    """Which AI providers this company uses and its default model; every signed-in
    identity reads it, the owner writes it."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    auth.domain(request.state.identity)
    with store.read() as c:
        return _providers_answer(request, c, Providers.load(c, settings), settings)


def _require_owner_live(auth, c, who, detail="Only the owner may choose the company's AI providers"):
    live = auth.fresh_identity(c, who)
    if live.role != "owner":
        raise Problem("forbidden", detail, 403)
    return live


@router.put("/api/v2/providers")
def providers_save(request: Request, body: M.ProvidersUpdate, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    who = request.state.identity
    auth.domain(who)
    if who.role != "owner":
        raise Problem("forbidden", "Only the owner may choose the company's AI providers", 403)

    def work(c):
        before, after = Providers.save(c, who.actor, body.model_dump(), H.now(), settings)
        model_login.hold_removals(c, settings)  # bots on the company's default may now run another tool
        H.event(
            c,
            who.actor,
            "providers.updated",
            "",
            {
                "before": {
                    k: before[k]
                    for k in (
                        "enabled",
                        "runtime",
                        "model",
                        "revision",
                        "auto_fallback",
                        "check_models",
                        "preset",
                        "meeting_model",
                    )
                },
                "after": {
                    k: after[k]
                    for k in (
                        "enabled",
                        "runtime",
                        "model",
                        "revision",
                        "auto_fallback",
                        "check_models",
                        "preset",
                        "meeting_model",
                    )
                },
            },
        )
        request.app.state.onboarding.hand_off(c)  # the company's model may be what makes the Assistant ready
        return _providers_answer(request, c, after, settings)

    return mutate(request, body, work, check=lambda c: _require_owner_live(auth, c, who))


@router.get("/api/v2/providers/gateway")
def gateway_view(request: Request, deps: Injected):
    """The Tico AI Gateway connection: whether it is set and where from. Its preview and the Gateway's last word on
    the key (working, revoked, the month's cap) only to the owner, who manages it. Never the key."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    who = request.state.identity
    auth.domain(who)
    if who.role == "owner":
        gateway_connection.check_soon(store, vault, settings)  # the page's answer is the last check's
    with store.read() as c:
        return gateway_connection.view(c, settings, manage=who.role == "owner")


@router.get("/api/v2/gateway")
def gateway_overview(request: Request, deps: Injected):
    """The Tico Gateway card on Settings > Providers: the connection (with spend against the cap for the owner), the picks the bots use, the
    models and the services."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    who = request.state.identity
    auth.domain(who)
    if who.role == "owner":
        gateway_connection.check_soon(store, vault, settings)
    with store.read() as c:
        return gateway_page.overview(c, settings, owner=who.role == "owner")


@router.get("/api/v2/gateway/catalog")
def gateway_catalog(request: Request, deps: Injected, query: str = ""):
    """The Gateway's lineup as an agent reads it: models, decisions and services, each with when to use it, its
    price and its ids (`tico_gateway_catalog`). `query` keeps the entries it matches."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    auth.domain(request.state.identity)
    with store.read() as c:
        gateway_page.catalog(c, settings)
    return gateway_tiers.lineup(query[:200])


@router.post("/api/v2/gateway/search")
@outbound_lane.on(outbound_lane.GATEWAY)
def gateway_search(request: Request, body: M.GatewaySearch, deps: Injected):
    """Web search through the Tico AI Gateway (`tico_gateway_search`), asked with the company's gateway key and, for a
    bot, as that bot. Whoever may call the API may ask; the Gateway meters it."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    who = request.state.identity
    auth.domain(who)
    if settings.rehearsal:
        raise Problem("rehearsal", "Search is off in rehearsal mode; nothing is sent to the Gateway", 503)
    with store.read() as c:
        key, base, _ = gateway_connection.target(c, vault, settings)
        header = gateway_connection.bot_header(c, vault, H.actor_id(who.actor)) if H.is_bot(who.actor) else {}
    if not key:
        raise Problem(
            "gateway_not_connected",
            "The Tico AI Gateway is not connected; the owner saves a gateway key in Settings > Providers",
            409,
        )
    status, answer, code = gateway_client.search(base, key, body.query, body.max_results, header)
    if status != 200:
        if status == 404:
            raise Problem("gateway_search_unavailable", "The Tico AI Gateway does not offer search yet", 503)
        raise Problem(
            "gateway_search_failed",
            f"Search failed: {code or status}",
            503 if status in (0, 429) or status >= 500 else 422,
        )
    return answer


@router.post("/api/v2/gateway/fetch")
@outbound_lane.on(outbound_lane.GATEWAY)
def gateway_fetch(request: Request, body: M.GatewayFetch, deps: Injected):
    """Read a web page or PDF through the Tico AI Gateway (`tico_gateway_fetch`), asked with the company's gateway key
    and, for a bot, as that bot. Whoever may call the API may ask; the Gateway meters it."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    who = request.state.identity
    auth.domain(who)
    if settings.rehearsal:
        raise Problem("rehearsal", "Fetch is off in rehearsal mode; nothing is sent to the Gateway", 503)
    with store.read() as c:
        key, base, _ = gateway_connection.target(c, vault, settings)
        header = gateway_connection.bot_header(c, vault, H.actor_id(who.actor)) if H.is_bot(who.actor) else {}
    if not key:
        raise Problem(
            "gateway_not_connected",
            "The Tico AI Gateway is not connected; the owner saves a gateway key in Settings > Providers",
            409,
        )
    status, answer, code = gateway_client.fetch(base, key, body.url, body.max_tokens, header)
    if status != 200:
        if status == 404:
            raise Problem("gateway_fetch_unavailable", "The Tico AI Gateway does not offer fetch yet", 503)
        raise Problem(
            "gateway_fetch_failed",
            f"Fetch failed: {code or status}",
            503 if status in (0, 429) or status >= 500 else 422,
        )
    return answer


@router.post("/api/v2/gateway/digest")
@outbound_lane.on(outbound_lane.GATEWAY)
def gateway_digest(request: Request, body: M.GatewayDigest, deps: Injected):
    """Group many items into one digest through the Tico AI Gateway (`tico_gateway_digest`), asked with the company's
    gateway key and, for a bot, as that bot. Whoever may call the API may ask; the Gateway meters it."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    who = request.state.identity
    auth.domain(who)
    if settings.rehearsal:
        raise Problem("rehearsal", "Digest is off in rehearsal mode; nothing is sent to the Gateway", 503)
    with store.read() as c:
        key, base, _ = gateway_connection.target(c, vault, settings)
        header = gateway_connection.bot_header(c, vault, H.actor_id(who.actor)) if H.is_bot(who.actor) else {}
    if not key:
        raise Problem(
            "gateway_not_connected",
            "The Tico AI Gateway is not connected; the owner saves a gateway key in Settings > Providers",
            409,
        )
    status, answer, code = gateway_client.digest(base, key, body.items, body.focus, body.style, header)
    if status != 200:
        if status == 404:
            raise Problem("gateway_digest_unavailable", "The Tico AI Gateway does not offer digest yet", 503)
        raise Problem(
            "gateway_digest_failed",
            f"Digest failed: {code or status}",
            503 if status in (0, 429) or status >= 500 else 422,
        )
    return answer


@router.post("/api/v2/gateway/images")
@outbound_lane.on(outbound_lane.GATEWAY)
def gateway_images(request: Request, body: M.GatewayImage, deps: Injected):
    """Make an image through the Tico AI Gateway (`tico_gateway_image`), asked with the company's gateway key and, for a
    bot, as that bot. Whoever may call the API may ask; the Gateway meters it."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    telemetry: Observability = request.app.state.observability
    image_slots: threading.BoundedSemaphore = request.app.state.image_slots
    who = request.state.identity
    auth.domain(who)
    if settings.rehearsal:
        raise Problem("rehearsal", "Images are off in rehearsal mode; nothing is sent to the Gateway", 503)
    with store.read() as c:
        key, base, _ = gateway_connection.target(c, vault, settings)
        header = gateway_connection.bot_header(c, vault, H.actor_id(who.actor)) if H.is_bot(who.actor) else {}
    if not key:
        raise Problem(
            "gateway_not_connected",
            "The Tico AI Gateway is not connected; the owner saves a gateway key in Settings > Providers",
            409,
        )
    _video_budget_refusal(store, telemetry, who, "images")
    if not image_slots.acquire(blocking=False):
        return JSONResponse(
            {
                "error": {
                    "code": "gateway_images_busy",
                    "detail": "Image making is busy; try again shortly",
                    "retryable": True,
                }
            },
            status_code=429,
            headers={"Retry-After": "10"},
        )
    try:
        status, answer, code = gateway_client.image(
            base,
            key,
            body.prompt,
            body.category,
            body.images,
            body.size,
            body.count,
            header,
            model=body.model,
            quality=body.quality,
        )
    finally:
        image_slots.release()
    if status != 200:
        if status == 404:
            raise Problem("gateway_image_unavailable", "The Tico AI Gateway does not make images yet", 503)
        raise Problem(
            "gateway_image_failed",
            f"Image failed: {code or status}",
            503 if status in (0, 429) or status >= 500 else 422,
        )
    return answer


def _gateway_for(store, vault, settings, who):
    """The company's gateway key, its base and the bot header for `who`; a Problem when the Gateway is not connected."""
    with store.read() as c:
        key, base, _ = gateway_connection.target(c, vault, settings)
        header = gateway_connection.bot_header(c, vault, H.actor_id(who.actor)) if H.is_bot(who.actor) else {}
    if not key:
        raise Problem(
            "gateway_not_connected",
            "The Tico AI Gateway is not connected; the owner saves a gateway key in Settings > Providers",
            409,
        )
    return key, base, header


def _video_budget_refusal(store, telemetry, who, what):
    """A Finance budget for video production at its cutoff refuses new pictures and videos (`what` names them)."""
    cut = None
    try:  # a fault in Finance refuses nothing (backend/modules/finance/finance/limits.py)
        with store.read() as c:
            cut = area_hooks.finance().video_cutoff(c, who.actor)
    except Exception as exc:  # noqa: BLE001  a fault in Finance refuses nothing (backend/modules/finance/finance/limits.py)
        telemetry.capture("finance_video_cutoff", exc)
    if cut is not None:
        raise Problem("video_budget_reached", f"{cut.name} budget reached: no new {what} until it is raised", 409)


@router.post("/api/v2/gateway/videos", status_code=202)
@outbound_lane.on(outbound_lane.GATEWAY, status_code=202)
def gateway_video(request: Request, body: M.GatewayVideo, deps: Injected):
    """Start a video through the Tico AI Gateway (`tico_gateway_video`), asked with the company's gateway key and, for a
    bot, as that bot. The answer is the job, queued: its id is checked with `GET /api/v2/gateway/videos/{id}`."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    telemetry: Observability = request.app.state.observability
    who = request.state.identity
    auth.domain(who)
    if settings.rehearsal:
        raise Problem("rehearsal", "Video is off in rehearsal mode; nothing is sent to the Gateway", 503)
    job = {"model": gateway_client.VIDEO_MODEL, **body.model_dump(exclude_none=True, exclude={"shot"})}
    # One charge per paid shot: a shot that started, is in flight or is unknown is answered before any check; a new
    # one is written down before it is sent and never sent again when its outcome is unknown (backend/paid_renders.py).
    operation = request.headers.get("idempotency-key")
    shot = paid_renders.shot_of(job, body.shot)  # hashed once, outside any transaction
    started, pin = paid_renders.resolve(store, who, shot, operation)  # the shot picked, sent as it is
    if started:
        return started
    key, base, header = _gateway_for(store, vault, settings, who)
    _video_budget_refusal(store, telemetry, who, "videos")
    status, answer, code = paid_renders.send(
        store,
        who,
        shot,
        lambda shot: gateway_client.video_submit(base, key, job, {**header, "Idempotency-Key": shot}),
        operation,
        pin,
    )
    if status != 202:
        if status == 404:
            raise Problem("gateway_video_unavailable", "The Tico AI Gateway does not make videos yet", 503)
        message = f"Video failed: {code or status}"
        if answer.get("detail"):  # the Gateway's reason for refusing this request, so the caller can fix it
            message += f": {answer['detail']}"
        raise Problem(
            "gateway_video_failed",
            message,
            503 if status in (0, 429) or status >= 500 else 422,
        )
    return answer


@router.post(
    "/api/v2/tasks/{tid}/shots/reconcile",
    **api_v2(
        "Tasks",
        "reconcileTaskShots",
        "A person marks a task's paid shots of unknown outcome reconciled: exactly the keys in `shots`, a "
        "required, non-empty list (1 to 50, as its wait showed them), never every one by default. They leave "
        "its Reconcile wait and are never sent again",
        ShotsReconciled,
    ),
)
def shots_reconcile(tid: str, request: Request, body: M.ShotsReconcile, deps: Injected):
    """Mark the card's paid shots of unknown outcome reconciled once its person checked Gateway usage
    (`tico_gateway_reconcile`, backend/paid_renders.py). A person who may comment on the card may, checked again on
    a replay of the same Idempotency-Key; never an agent. The receipt holds the task the id named, never only what was typed: a
    replay through a prefix that now names another task is a conflict."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    from types import SimpleNamespace

    from . import task_reads

    who = request.state.identity
    if who.role == "bot" or getattr(who, "via", "") or getattr(who, "task_actor", None) or not H.is_human(who.actor):
        # An agent never clears a wait on its own shots: the person checks Gateway usage.
        raise Problem("forbidden", "Only a person, signed in as themselves, marks paid shots reconciled", 403)
    with store.read() as c:
        task_id = auth.resolve_task(c, who, tid)
    keyed = SimpleNamespace(model_dump=lambda: {**body.model_dump(), "task": task_id})
    return mutate(
        request,
        keyed,
        lambda c: {"reconciled": paid_renders.reconcile(c, who.actor, task_id, body.shots)},
        check=lambda c: task_reads.comment_rights(c, auth, who, task_id),
    )


@router.get("/api/v2/gateway/videos/{job_id}")
@outbound_lane.on(outbound_lane.GATEWAY)
def gateway_video_status(job_id: str, request: Request, deps: Injected):
    """A video job's state, and its price once it is done (`tico_gateway_video_status`)."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    who = request.state.identity
    auth.domain(who)
    key, base, header = _gateway_for(store, vault, settings, who)
    status, answer, code = gateway_client.video_status(base, key, job_id, header)
    if status == 404:
        raise Problem("gateway_video_not_found", "No such video", 404)
    if status != 200:
        raise Problem("gateway_video_failed", f"Video status failed: {code or status}", 503)
    return answer


@router.get("/api/v2/gateway/videos/{job_id}/content")
@outbound_lane.on(outbound_lane.GATEWAY)
def gateway_video_content(job_id: str, request: Request, deps: Injected):
    """The MP4 of a done video, read through the server (`tico_gateway_video_status` saves it). HQ keeps none."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    who = request.state.identity
    auth.domain(who)
    key, base, header = _gateway_for(store, vault, settings, who)
    status, data, code = gateway_client.video_content(base, key, job_id, header)
    if status == 200 and code == "too_large":
        raise Problem("gateway_video_too_large", "The video is too large to fetch", 413)
    if status == 200:
        return Response(
            data,
            media_type="video/mp4",
            headers={
                "X-Content-SHA256": hashlib.sha256(data).hexdigest(),
                "Cache-Control": "no-store, no-transform",
            },
        )
    if status == 404:
        raise Problem("gateway_video_not_found", "No such video", 404)
    if status == 409 and code == "failed":
        raise Problem("gateway_video_failed", "The video failed; nothing was charged", 409)
    if status == 409:
        raise Problem("gateway_video_not_ready", "The video is not ready yet", 409)
    if status == 410:
        raise Problem("gateway_video_expired", "The video has expired at the Gateway", 410)
    raise Problem("gateway_video_failed", f"Video fetch failed: {code or status}", 503)


_DATA_RECEIPT = "binding IS NULL AND actor=? AND operation='gateway_data' AND key=?"


def _reserve_data(store, who, operation, fingerprint):
    # The receipt survives a restart between the paid call and its answer. It keeps only the job id, if any.
    with store.transaction(durable=True) as c:
        validate_identity(c, who)
        prior = c.execute(f"SELECT request_hash, response FROM idempotency WHERE {_DATA_RECEIPT}", operation).fetchone()
        if prior:
            if not hmac.compare_digest(prior["request_hash"], fingerprint):
                raise Problem(
                    "idempotency_conflict",
                    "This Idempotency-Key belongs to different lookup details or a previous Gateway connection",
                    409,
                )
            return json.loads(prior["response"])
        c.execute(
            "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at)"
            " VALUES(?,'gateway_data',?,?,'{}',?)",
            (*operation, fingerprint, H.now()),
        )
        return None


def _data_problem(status, answer, code, service):
    if status == 404 or code == "unconfigured":
        return Problem("gateway_data_unavailable", f"The Tico AI Gateway does not offer {service} yet", 503)
    if status == 422:
        # Email validation describes the field without relaying vendor text that could contain the address.
        detail = answer.get("detail") if service != "email-check" else None
        return Problem("gateway_data_invalid", detail or "The Gateway refused the lookup's fields", 422)
    limited = code == "rate_limited"
    return Problem("gateway_data_failed", f"{service} failed: {code or status}", 429 if limited else 422, limited)


def _data_unconfirmed():
    return Problem(
        "gateway_data_unconfirmed",
        "The Gateway did not confirm this lookup. Check Gateway usage before trying another operation ID",
        409,
    )


def _data_response(answer, status=200):
    answer = {("job_id" if field == "id" else field): value for field, value in answer.items()}
    return JSONResponse(answer, status_code=status, headers={"Cache-Control": "no-store"})


def _read_data_job(base, key, job_id, headers, *, replay=False):
    status, answer, code = gateway_client.data_job(base, key, job_id, headers)
    if status == 404:
        raise Problem("gateway_data_job_not_found", "No such data job", 404)
    if status == 410:
        raise Problem("gateway_data_job_expired", "The job's results expired at the Gateway", 410)
    if status != 200:
        raise Problem("gateway_data_failed", f"Job status failed: {code or status}", 503)
    return _data_response(answer, 202 if replay and answer.get("status") == "running" else 200)


@router.post("/api/v2/gateway/data/{service}")
@outbound_lane.on(outbound_lane.GATEWAY)
def gateway_data(service: str, request: Request, body: M.GatewayData, deps: Injected):
    """Run a paid lookup. The same caller and operation can only submit once within the retry window."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    services: Services = request.app.state.providers_routes_services
    who = request.state.identity
    auth.domain(who)
    if service not in gateway_client.DATA_SERVICES:
        raise Problem("not_found", "No such Gateway data service", 404)
    if settings.rehearsal:
        raise Problem("rehearsal", "Data lookups are off in rehearsal mode", 503)
    key, base, headers = _gateway_for(store, vault, settings, who)
    retry = request.headers.get("idempotency-key", "")
    if not 0 < len(retry) <= 200:
        raise Problem("idempotency_key", "Provide an Idempotency-Key of 1–200 characters", 422)
    sent = body.model_dump(exclude_unset=True)
    fingerprint = hmac.digest(key.encode(), json.dumps([base, service, sent], sort_keys=True).encode(), "sha256")
    operation = (who.actor, hashlib.sha256(retry.encode()).hexdigest())
    if not services.data_slots.acquire(blocking=False):
        raise Problem("gateway_data_busy", "Data lookups are busy; try again shortly", 429, True)
    try:
        prior = _reserve_data(store, who, operation, fingerprint.hex())
        if prior is not None:
            if job_id := prior.get("job_id"):
                return _read_data_job(base, key, job_id, headers, replay=True)
            if prior.get("complete"):
                raise Problem(
                    "gateway_data_already_checked", "This email check already ran. Its results are not kept", 409
                )
            raise _data_unconfirmed()
        status, answer, code = gateway_client.data_call(base, key, service, sent, headers)
    finally:
        services.data_slots.release()

    if status in (200, 202):
        with cast("AbstractContextManager[sqlite3.Connection]", store.transaction(durable=True)) as c:
            receipt = {"job_id": answer["id"]} if service != "email-check" else {"complete": True}
            c.execute(f"UPDATE idempotency SET response=? WHERE {_DATA_RECEIPT}", (json.dumps(receipt), *operation))
        return _data_response(answer, status)

    # Only a definite refusal permits another send. A lost or ambiguous answer may already have cost money.
    if status in (401, 404, 422, 429) or code == "unconfigured":
        with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
            c.execute(f"DELETE FROM idempotency WHERE {_DATA_RECEIPT}", operation)
        raise _data_problem(status, answer, code, service)
    raise _data_unconfirmed()


@router.get("/api/v2/gateway/data/jobs/{job_id}")
@outbound_lane.on(outbound_lane.GATEWAY)
def gateway_data_job(job_id: str, request: Request, deps: Injected):
    """Read a data job with the same company's Gateway key."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    who = request.state.identity
    auth.domain(who)
    if settings.rehearsal:
        raise Problem("rehearsal", "Data lookups are off in rehearsal mode", 503)
    key, base, headers = _gateway_for(store, vault, settings, who)
    return _read_data_job(base, key, job_id, headers)


def _openrouter_admin(auth, c, who):
    """`who` as they stand under the write's lock: an owner or admin demoted since the request began changes nothing."""
    live = auth.fresh_identity(c, who)
    validate_identity(c, live)
    openrouter_key.require_admin(auth, live)
    return live


@router.post("/api/v2/providers/openrouter")
def openrouter_save(request: Request, body: openrouter_key.OpenRouterKey, deps: Injected):
    """Paste the company's OpenRouter key, or a new one in its place. The key is sealed at once and never in an answer."""
    auth = deps.auth
    assistant = deps.settings.assistant_bot
    who = request.state.identity
    auth.domain(who)
    vault: Vault = request.app.state.vault
    return vault.change(
        who,
        request.url.path,
        request.headers.get("idempotency-key"),
        body,
        lambda c, w: _openrouter_admin(auth, c, w),
        lambda c: openrouter_key.save(c, auth.fresh_identity(c, who), vault, assistant, body),
    )


@router.delete("/api/v2/providers/openrouter")
def openrouter_remove(request: Request, deps: Injected):
    auth = deps.auth
    assistant = deps.settings.assistant_bot
    who = request.state.identity
    auth.domain(who)
    vault: Vault = request.app.state.vault
    with deps.store.transaction(notify=True) as c:  # a key that goes tells the computers
        return openrouter_key.remove(c, _openrouter_admin(auth, c, who), vault, assistant)


@router.put("/api/v2/providers/gateway")
def gateway_save(request: Request, body: M.GatewayConnectionSave, deps: Injected):
    """Save the gateway key (and URL), then ask the Gateway about it. The owner only; the key is sealed at once and
    is never in a response, an event or the idempotency table (this route keeps no receipt)."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    who = request.state.identity
    auth.domain(who)
    vault: Vault = request.app.state.vault
    with store.transaction(notify=True) as c:  # a key that comes or goes tells the computers (_write)
        from .auth import validate_identity

        live = auth.fresh_identity(c, who)
        validate_identity(c, live)
        gateway_connection.save(
            c,
            vault,
            live,
            {
                "key": body.key.get_secret_value() if body.key else "",
                "url": body.url,
                "expected_revision": body.expected_revision,
                "credentials": body.credentials,
            },
            H.now(),
            settings,
        )
    gateway_connection.check_now(store, vault, settings)
    if cloud_access.cell():
        cloud_access.sync_later(store, vault, settings)  # a Tico Cloud cell's new key: its access answer, now
    with store.read() as c:
        return gateway_connection.view(c, settings, manage=True)


@router.delete("/api/v2/providers/gateway")
def gateway_clear(request: Request, deps: Injected):
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    who = request.state.identity
    auth.domain(who)
    with store.transaction(notify=True) as c:  # a key that comes or goes tells the computers (_write)
        from .auth import validate_identity

        live = auth.fresh_identity(c, who)
        validate_identity(c, live)
        gateway_connection.clear(c, live, H.now(), settings)
        return gateway_connection.view(c, settings, manage=True)


@router.post("/api/v2/providers/gateway/automatic")
def gateway_automatic(request: Request, deps: Injected):
    """Connect automatically again after the owner cleared the install's automatic key: the install enrolls with
    its own secret on the next check, which starts now."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    who = request.state.identity
    auth.domain(who)
    with store.transaction() as c:
        from .auth import validate_identity

        live = auth.fresh_identity(c, who)
        validate_identity(c, live)
        gateway_connection.automatic_on(c, live, H.now())
    gateway_connection.check_later(store, vault, settings)
    with store.read() as c:
        return gateway_connection.view(c, settings, manage=True)


@router.post("/api/v2/providers/gateway/check")
def gateway_check(request: Request, deps: Injected):
    """Check now: ask the Gateway whether the key works and how much of its cap is used."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    vault: Vault = request.app.state.vault
    who = request.state.identity
    auth.domain(who)
    gateway_connection.owner_only(who)
    gateway_connection.check_now(store, vault, settings)
    with store.read() as c:
        return gateway_connection.view(c, settings, manage=True)
