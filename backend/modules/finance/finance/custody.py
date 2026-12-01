# pyright: strict
"""Finance's custody (backend/custody_hooks.py): what it does for the records and secrets it keeps in the company's
database, whether Finance runs for the company or not. Registered once a process (backend/modules/finance/registration.py).

- The vault keys its connections read (`fin_connections.credential_ref`): a key one still reads is refused deletion.
- Its payees' keyed fingerprints (`fin_recipients.details_hash`, HMAC with the vault's data key): a vault rotation
  computes them again with the fresh key.
- Its tables in a dev copy: classified (DEV_COPY_KEPT, DEV_COPY_EMPTIED) and made inert (`scrub_dev_copy`).
- The org-chart triggers that move its view version (store/tico.py `watch_org`), made on every start.

Each step is idempotent, reads no provider and does nothing on a database without Finance's tables."""

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any

from ....custody_hooks import KeySource, Rekeyed
from . import actions
from .core import feeds
from .store import tico

_feeds: Any = feeds  # loosely typed: used with the types it has
_actions: Any = actions
PAYEE = "fin_recipients.details_hash"


def fingerprint(key: bytes, context: str, value: str) -> str:
    """store/tico.py `fingerprint`, with a given key."""
    return hmac.new(key, f"tico-finance:{context}:".encode() + value.encode(), hashlib.sha256).hexdigest()


def _columns(c: Any, table: str) -> set[str]:
    return {str(row[1]) for row in c.execute(f"PRAGMA table_info({table})").fetchall()}


class Custody:
    label = "Finance"
    dev_copy_kept: Sequence[str] = tuple(_actions.DEV_COPY_KEPT)
    dev_copy_emptied: Sequence[str] = tuple(_actions.DEV_COPY_EMPTIED)

    def key_sources(self, c: Any, key_ids: Sequence[str]) -> list[KeySource]:
        """The Finance connections (fin_connections) that read one of these keys and are not disconnected, oldest
        first; none on a database without Finance's tables."""
        ids = [str(k) for k in key_ids if k]
        if not ids:
            return []
        try:
            rows = c.execute(
                f"SELECT credential_ref, name, provider, last_sync_at FROM fin_connections WHERE credential_ref "
                f"IN ({','.join('?' * len(ids))}) AND status<>'disconnected' ORDER BY created_at, id",
                ids,
            ).fetchall()
        except sqlite3.OperationalError as exc:  # no Finance tables here
            if "no such table" not in str(exc):
                raise
            return []
        return [KeySource(str(r[0]), str(r[1] or r[2] or "it"), str(r[3]) if r[3] is not None else None) for r in rows]

    def rekey(self, c: Any, plain: Mapping[str, bytes], old: bytes, fresh: bytes) -> Rekeyed:
        """Each payee's fingerprint of its bank details, computed again with the fresh key. For a bank recipient the
        details are sealed in its `details_ref` credential, which the rotation opened (`plain`). A check recipient's
        fingerprint is of its mailing address, which the row does not keep: it cannot be recomputed and is counted
        stale (it only stops a duplicate check recipient from being refused as one), as is one whose details do not
        read or whose fingerprint was not made with `old`."""
        if not {"id", "method", "details_hash", "details_ref"} <= _columns(c, "fin_recipients"):
            return Rekeyed()
        resealed, stale = 0, 0
        for row in c.execute("SELECT id,method,details_hash,details_ref FROM fin_recipients").fetchall():
            opened = plain.get(str(row[3] or ""))
            if row[1] == "check" or opened is None:
                stale += 1
                continue
            try:
                digest = str(_feeds.details_hash(row[1], json.loads(opened)))
            except Exception:  # noqa: BLE001 - details that do not read as bank details: counted as stale
                stale += 1
                continue
            if not hmac.compare_digest(str(row[2]), fingerprint(old, "payee", digest)):
                stale += 1
                continue
            c.execute(
                "UPDATE fin_recipients SET details_hash=? WHERE id=?", (fingerprint(fresh, "payee", digest), row[0])
            )
            resealed += 1
        return Rekeyed(resealed={PAYEE: resealed} if resealed else {}, stale={PAYEE: stale} if stale else {})

    def scrub_dev_copy(self, c: Any, at: str) -> dict[str, int]:
        return dict(_actions.scrub_dev_copy(c, at))

    def on_init(self, c: Any) -> None:
        tico.watch_org(c)


CUSTODY = Custody()
