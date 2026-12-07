"""Secrets an older server kept outside the vault's one encrypted store, moved in at each start once the vault's key is
warm (`settle`, from backend/app.py). The upgrade that made each store moved what it could open then; a value it could
not (KMS unreachable, the key file missing) stayed where it was, still read there by its owner, and is logged by name,
never by value.

- A Settings > Models subscription's value, sealed in its own row (`model_subscriptions.sealed`, context
  `model_subscription:<id>`), becomes the service row `model-subscription-<id>`; the subscription points at it
  (`credential_id`) and `sealed` is emptied.
- The Tico AI Gateway key and the install's secret, sealed in the `registry_metadata` record `gateway-connection`,
  become the service rows `gateway-key` and `gateway-install-secret`; the record keeps a reference (`vault:<tag>`).
- The Tico company server key, sealed in the record `company-server`, becomes the service row `company-server-key`.
- A Growth file source's signing secret in `growth_source_secrets` (sealed under `growth_sources:<id>`, or plaintext from
  before it was sealed) becomes the service row `growth-source-<id>`, and its old row is deleted.

Running a move again changes nothing: a moved value is no longer where it looks. The vault's key is loaded before the
store's writer is taken, so KMS is never called while it is held.
"""

import json
import logging
import sqlite3

from backend.credentials import KEPT, keep_service
from backend.store import Problem

SUBSCRIPTION = "model-subscription-"
# registry_metadata key -> {record field: (service row, its name, the context it was sealed under, source)}
RECORDS = {
    "gateway-connection": {
        "key": ("gateway-key", "Tico AI Gateway key", "gateway-connection:key", "gateway"),
        "install_secret": (
            "gateway-install-secret",
            "Tico AI Gateway install secret",
            "gateway-connection:install",
            "gateway",
        ),
    },
    "company-server": {"key": ("company-server-key", "Tico company server key", "company-server:key", "company")},
}
SEALED_SUBSCRIPTIONS = (
    "SELECT id,sealed,added_by,created_at FROM model_subscriptions WHERE credential_id IS NULL AND sealed<>''"
)
GROWTH_ROW = "growth-source-"
GROWTH_NAME = "Growth file source signing secret"
GROWTH_CONTEXT = "growth_sources:"
GROWTH_LEFT = "SELECT source_id,signing_secret FROM growth_source_secrets"
log = logging.getLogger("tico.vault_leftovers")


def _record(conn, key):
    row = conn.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()
    try:
        record = json.loads(row[0]) if row else None
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _sealed(record, field):
    stored = record.get(field)
    return isinstance(stored, str) and bool(stored) and not stored.startswith(KEPT)


def _open(conn, cipher, context, stored, name):
    """The value, or None (logged) when the vault's key is out of reach or does not open it."""
    try:
        return cipher.unseal(conn, context, stored)
    except Problem as exc:
        log.warning("secret not moved into the vault: category=%s id=%s detail=%s", exc.code, name, exc.detail)
        return None


def left(conn):
    """Whether a model subscription, gateway or company server secret is still sealed outside the vault."""
    if conn.execute(SEALED_SUBSCRIPTIONS + " LIMIT 1").fetchone():
        return True
    return any(
        record and any(_sealed(record, field) for field in fields)
        for record, fields in ((_record(conn, key), fields) for key, fields in RECORDS.items())
    )


def move(conn, cipher):
    """Move every model subscription, gateway and company server secret still sealed outside the vault, each on its
    own. Returns how many moved."""
    moved = 0
    for sub in conn.execute(SEALED_SUBSCRIPTIONS).fetchall():
        value = _open(
            conn, cipher, "model_subscription:" + sub["id"], sub["sealed"], "model_subscriptions:" + sub["id"]
        )
        if value is None:
            continue
        cid = SUBSCRIPTION + sub["id"]
        keep_service(
            conn,
            cipher,
            cid,
            "Model subscription",
            value,
            sub["added_by"],
            "model_subscriptions",
            sub["created_at"],
            reference=False,  # the subscription names the row by id
        )
        conn.execute("UPDATE model_subscriptions SET credential_id=?,sealed='' WHERE id=?", (cid, sub["id"]))
        moved += 1
    for key, fields in RECORDS.items():
        record = _record(conn, key)
        if not record:
            continue
        before = moved
        for field, (cid, name, context, source) in fields.items():
            if not _sealed(record, field):
                continue
            value = _open(conn, cipher, context, record[field], f"{key}:{field}")
            if value is not None:
                record[field] = keep_service(conn, cipher, cid, name, value, "tico", source)
                moved += 1
        if moved > before:
            conn.execute("UPDATE registry_metadata SET value=? WHERE key=?", (json.dumps(record, sort_keys=True), key))
    return moved


def growth_left(conn):
    """Whether a Growth file source's signing secret is still kept outside the vault."""
    return conn.execute(GROWTH_LEFT + " LIMIT 1").fetchone() is not None


def growth_move(conn, cipher):
    """Move every Growth signing secret still kept outside the vault, each on its own. Returns how many moved."""
    moved = 0
    for sid, stored in conn.execute(GROWTH_LEFT).fetchall():
        try:
            # A plaintext row opens without the vault's key, but keeping it needs the key: both stay in the try.
            value = cipher.unseal(conn, GROWTH_CONTEXT + sid, stored)
            keep_service(conn, cipher, GROWTH_ROW + sid, GROWTH_NAME, value, "tico", "growth", reference=False)
            if not conn.execute(
                "SELECT 1 FROM credentials WHERE id=? AND kind='service'", (GROWTH_ROW + sid,)
            ).fetchone():
                # keep_service writes nothing over a row of another kind: the only copy stays where it is.
                raise Problem("conflict", "another vault entry holds this id", 409)
        except Problem as exc:
            log.warning(
                "secret not moved into the vault: category=%s id=growth_source_secrets:%s detail=%s",
                exc.code,
                sid,
                exc.detail,
            )
            continue
        conn.execute("DELETE FROM growth_source_secrets WHERE source_id=?", (sid,))
        moved += 1
    return moved


def _ready(store, cipher):
    """Whether the vault's key is in memory, loaded outside the store's writer (`CredentialCipher.prepare`), so a move
    under the writer calls KMS for no row. None when it is; otherwise why not."""
    try:
        cipher.prepare(store)
    except Problem as exc:
        return exc.detail
    if cipher.cached is None and cipher.storage != "local":  # a local key is a file beside the database, not a call
        return "the vault has no key yet"
    return None


def settle(store, cipher):
    """At each start, after the vault's key is warm: move what an earlier start could not, each kind on its own. A read
    when nothing is left. A key out of reach leaves everything for a later start. Returns how many moved."""
    moved, why = 0, False
    for name, is_left, move_all in (("secrets", left, move), ("Growth signing secrets", growth_left, growth_move)):
        try:
            with store.read() as c:
                if not is_left(c):
                    continue
            if why is False:
                why = _ready(store, cipher)
            if why:
                log.warning("%s not moved into the vault: category=vault_unavailable detail=%s", name, why)
                continue
            with store.transaction() as c:
                count = move_all(c, cipher)
        except (Problem, sqlite3.Error, OSError, ValueError) as exc:  # a busy database or a vault out of reach
            log.warning("%s not moved into the vault: category=unavailable detail=%s", name, type(exc).__name__)
            continue
        if count:
            log.info("Moved %d %s into the vault", count, name)
        moved += count
    return moved
