"""A Growth file source's signing secret in the vault's one encrypted store: each row an older server kept in
`growth_source_secrets` (sealed under `growth_sources:<id>`, or plaintext from before it was sealed) becomes the service
row `growth-source-<id>` of `credentials` (backend/credentials.py `keep_service`), and its old row is deleted.

As in 20261117103033_one_encrypted_store, a row that does not open here (KMS unreachable, the key file missing) is left
where it is and logged by its source id, never by value, and the start goes on. The source's address still opens it
there (backend/modules/growth/growth_sync.py `open_secret`), and every later start moves what is left (`settle`, from
backend/app.py). Running this again changes nothing: a moved row is no longer where this looks.
"""

import logging
import os
import sqlite3
from pathlib import Path

from backend.credentials import KEY_FILE, CredentialCipher, keep_service
from backend.store import Problem

ROW = "growth-source-"
NAME = "Growth file source signing secret"
CONTEXT = "growth_sources:"
LEFT = "SELECT source_id,signing_secret FROM growth_source_secrets"
log = logging.getLogger("tico.migrations.growth_secrets")


def up(conn, kms=None):
    # The vault's cipher reads its key row by column name, whatever rows this connection makes.
    factory, conn.row_factory = conn.row_factory, sqlite3.Row
    try:
        folder = Path(next(r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main")).parent
        kms_key = os.environ.get("TICO_CREDENTIAL_KMS_KEY", "").strip()
        move(conn, CredentialCipher(kms_key, kms, key_file=folder / KEY_FILE))
    finally:
        conn.row_factory = factory


def left(conn):
    """Whether a signing secret is still kept outside the vault."""
    return conn.execute(LEFT + " LIMIT 1").fetchone() is not None


def move(conn, cipher):
    """Move every signing secret still kept outside the vault, each on its own. Returns how many moved."""
    moved = 0
    for sid, stored in conn.execute(LEFT).fetchall():
        try:
            # A plaintext row opens without the vault's key, but keeping it needs the key: both stay in the try.
            value = cipher.unseal(conn, CONTEXT + sid, stored)
            keep_service(conn, cipher, ROW + sid, NAME, value, "tico", "growth", reference=False)
            if not conn.execute("SELECT 1 FROM credentials WHERE id=? AND kind='service'", (ROW + sid,)).fetchone():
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


def settle(store, cipher):
    """At each start, after the vault's key is warm: move what an earlier start could not. A read when nothing is left."""
    try:
        with store.read() as c:
            if not left(c):
                return 0
        with store.transaction() as c:
            moved = move(c, cipher)
    except (Problem, sqlite3.Error, OSError, ValueError) as exc:  # a busy database or a vault out of reach: next start
        log.warning("signing secrets not moved into the vault: category=unavailable detail=%s", type(exc).__name__)
        return 0
    if moved:
        log.info("Moved %d Growth signing secrets into the vault", moved)
    return moved
