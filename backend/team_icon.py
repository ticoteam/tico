"""One public team logo, normalized to PNG for desktop builds."""

import asyncio
import hashlib
import io
import json
import logging
import threading
import warnings
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from PIL import Image, UnidentifiedImageError

from . import api_routing, blobs
from .deps import Injected
from .store import H, Problem, encode

LIMIT = 1024 * 1024
PIXELS = 16 * 1024 * 1024
KEY = "team_icon"
LOG = logging.getLogger("tico.team_icon")
# Serializes concurrent team-icon replacements without holding the SQLite writer gate during storage I/O.
_ICON_LOCK = threading.Lock()


def _delete_blob(storage: Any, digest: str) -> None:
    try:
        if storage.bucket:
            storage.s3.delete_object(Bucket=storage.bucket, Key=storage.s3_key(digest))
        (storage.directory / storage.key(digest)).unlink(missing_ok=True)
    except Exception as exc:
        raise Problem(
            "blob_storage",
            "Previous team icon cleanup failed; check storage permissions and disk space, then retry",
            503,
            True,
        ) from exc


def _cleanup_retired(store: Any, storage: Any, *, skip_digest: str | None = None) -> None:
    """Delete any retired team icon blob outside SQLite write locks, then clear its metadata marker."""
    with store.read() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
        if not row:
            return
        icon = json.loads(row[0])
        old = icon.get("retired_digest")
        if not old:
            return
        should_delete = (
            old != skip_digest
            and old != icon.get("digest")
            and not c.execute("SELECT 1 FROM blobs WHERE digest=?", (old,)).fetchone()
        )
    if should_delete:
        _delete_blob(storage, old)
    with store.transaction() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
        if not row:
            return
        icon = json.loads(row[0])
        if icon.get("retired_digest") != old:
            return
        if should_delete:
            c.execute("DELETE FROM blob_locations WHERE digest=?", (old,))
        icon.pop("retired_digest", None)
        c.execute("UPDATE registry_metadata SET value=? WHERE key=?", (encode(icon), KEY))


def _remove_orphan(store: Any, storage: Any, digest: str) -> None:
    """Best-effort cleanup of a newly uploaded icon blob when the DB transaction failed to commit."""
    try:
        with store.read() as c:
            if c.execute("SELECT 1 FROM blobs WHERE digest=?", (digest,)).fetchone():
                return
            row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
            if row:
                icon = json.loads(row[0])
                if digest in (icon.get("digest"), icon.get("retired_digest")):
                    return
        if storage.bucket:
            storage.s3.delete_object(Bucket=storage.bucket, Key=storage.s3_key(digest))
        (storage.directory / storage.key(digest)).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 - best-effort cleanup must not mask the transaction error
        LOG.warning("Failed to clean up orphaned team icon blob %s", digest, exc_info=True)


def png(data):
    if len(data) > LIMIT:
        raise Problem("too_large", "Team icon must be at most 1 MB", 413)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.format not in ("PNG", "JPEG", "WEBP"):
                    raise ValueError()
                if image.width * image.height > PIXELS:
                    raise ValueError()
                image.load()
                image.thumbnail((1024, 1024))
                image = image.convert("RGBA")
                image.info.clear()
                # Desktop icon generators require a square; retain the entire logo.
                side = max(image.width, image.height)
                square = Image.new("RGBA", (side, side))
                square.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
                image = square
                while True:
                    out = io.BytesIO()
                    image.save(out, format="PNG")
                    if out.tell() <= LIMIT:
                        return out.getvalue()
                    image.thumbnail((max(1, image.width // 2), max(1, image.height // 2)))
    except (
        ValueError,
        OSError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise Problem("icon_type", "Use a valid PNG, JPEG or WebP image", 422) from exc


def current_digest(c):
    """The digest of the team icon now set, or None when none is."""
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
    return json.loads(row[0])["digest"] if row else None


router = api_routing.router()


@router.get("/api/v2/team/icon")
@api_routing.guarded(public_auth="all")
def get_icon(request: Request, deps: Injected):
    store: Any = deps.store
    storage = request.app.state.blobs
    with store.read() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
    if not row:
        raise Problem("not_found", "No team icon is set", 404)
    icon = json.loads(row[0])
    etag = '"' + icon["digest"] + '"'
    headers = {"ETag": etag, "Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"}
    matches = [value.strip().removeprefix("W/") for value in request.headers.get("if-none-match", "").split(",")]
    if etag in matches or "*" in matches:
        return Response(status_code=304, headers=headers)
    return Response(storage.get(icon["digest"]), media_type="image/png", headers=headers)


@router.post("/api/v2/team/icon")
@api_routing.guarded(body_limit=api_routing.BodyLimit(1024 * 1024))
async def set_icon(request: Request, deps: Injected):
    store: Any = deps.store
    storage = request.app.state.blobs
    who = request.state.identity
    if who.role != "owner":
        raise Problem("forbidden", "Only the owner changes the team icon", 403)
    data = await asyncio.to_thread(png, await request.body())
    digest = hashlib.sha256(data).hexdigest()

    def save(c):
        previous = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
        icon = json.loads(previous[0]) if previous else None
        if icon:
            c.execute(
                "UPDATE blobs SET digest=?,size=?,created_at=? WHERE id=?", (digest, len(data), H.now(), icon["id"])
            )
        else:
            icon = blobs.register(c, who, digest, len(data), "team-icon.png", "image/png")
        value = {"id": icon["id"], "digest": digest}
        if previous and icon["digest"] != digest:
            value["retired_digest"] = icon["digest"]
        c.execute(
            "INSERT INTO registry_metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (KEY, encode(value)),
        )
        return {"url": "/api/v2/team/icon", "content_type": "image/png"}

    def write():
        with _ICON_LOCK:
            # Refuse another replacement if the previous cleanup is still failing, running storage I/O outside
            # any SQLite write lock. At most one retired logo is kept.
            _cleanup_retired(store, storage, skip_digest=digest)
            # Upload the new icon bytes before taking the SQLite write lock so storage I/O never stalls writers.
            storage.put(data, "image/png")
            try:
                result = store.mutate(
                    who, request.url.path, request.headers.get("idempotency-key"), {"digest": digest}, save
                )
            except BaseException:
                _remove_orphan(store, storage, digest)
                raise
            # Cleanup follows the committed replacement. Retries also finish a pending cleanup
            # when the idempotency response is replayed, without storing another logo.
            _cleanup_retired(store, storage)
            return result

    return await asyncio.to_thread(write)
