# pyright: strict
"""Health's checks of the server itself: backups and how far behind they are, sealed secrets and the credential key, sign-in and proxies, server settings, and where files are stored.

health.py re-exports every name here, and the code reaches health's own helpers and imports through `_HE()` at call time, so a test that patches `health.<name>` still reaches it.
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from datetime import datetime


# What health re-exports: the private ones too, which health itself and its callers use.
__all__ = [
    "BACKUP_UNSENT_FILES",
    "PROXIES",
    "_age_status",
    "_unsent_limit",
    "_backups",
    "_key_files_words",
    "SEALED_FIX",
    "_sealed_secrets",
    "KEY_LOST",
    "_signin",
    "_server_settings",
    "storage_settings",
    "storage_view",
]


def _HE() -> Any:
    from . import health

    return cast(Any, health)


# A backup location that stays behind the database is warned about and then marked bad (replication.behind_warn_seconds,
# replication.BEHIND_BAD_MIN_S). More local files than _unsent_limit() in Litestream's level-0 folder means uploads are not
# getting through. The floor is for the default one-minute sync; a longer interval holds more files between uploads.
BACKUP_UNSENT_FILES = 1000


PROXIES = {
    "cloudflare": "Cloudflare Access",
    "aws-alb": "an AWS load balancer",
    "oidc": "OpenID Connect",
    "owner-link": "the owner sign-in link Tico sends",
}


def _age_status(stamp: Any):
    """ok, warn or bad by how old a status-file time is: `behind_since` (how long the backup location has been behind the
    database) or `checked_at` (when the loop last read it). A missing time is ok. The warning waits for ten sync intervals
    (replication.behind_warn_seconds); bad past an hour, or past that warning time when it is later. It is judged from the
    time itself, never from the age of the last copy: a quiet database writes nothing new and is not behind."""
    HE = _HE()
    if not stamp:
        return "ok"
    at = HE.H.parse_ts(stamp)
    if at is None:
        return "warn"
    now: "datetime | None" = HE.H.parse_ts(HE.H.now())  # H.parse_ts: an aware datetime, None when it cannot be read
    assert now is not None, "H.now() is always a time H.parse_ts reads"
    age = (now - at).total_seconds()
    warn_after = HE.replication.behind_warn_seconds()
    if age > max(HE.replication.BEHIND_BAD_MIN_S, warn_after):
        return "bad"
    return "warn" if age > warn_after else "ok"


def _unsent_limit():
    """How many local level-0 files count as a pile-up. Litestream writes one local file a second on a busy database and
    uploads once per sync interval, so two sync intervals' worth of files is normal; the floor is the one-minute default."""
    HE = _HE()
    return max(HE.BACKUP_UNSENT_FILES, 2 * HE.replication.sync_interval_seconds())


def _dict(value: object) -> dict[str, Any]:
    """`value` when it is a dict, else an empty one: what the status file reported, read as JSON."""
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _backups(config: Any, settings: Any):
    HE = _HE()
    backup = _dict(config.get("backup"))
    fix = HE._fix("Backup settings", "https://github.com/ticoteam/tico/blob/main/docs/install.md#backups-and-restore")
    if not backup.get("mode"):  # not reported, or not a dict
        return HE._check("backups", "Backups", "unknown", "This server does not report its backup state.")
    mode = str(backup["mode"]).replace("_", "-")
    last = backup.get("last_replicated_at") or ""
    since = backup.get("behind_since") or ""
    target = str(backup.get("target_kind") or "")
    key = _dict(backup.get("credential_key"))
    key_here = bool(key.get("present"))  # a local credential key (/data/credential.key) is in use
    key_copied = bool(key.get("current"))
    files = _dict(backup.get("key_files"))
    # github-app.key (backend/replication.py): present ones that the backup does not hold as they are now
    uncopied = sorted(
        name
        for name, state in files.items()
        if _dict(state).get("present") and not _dict(state).get("current")  # a state that is not a dict: absent
    )
    if mode == "off":
        return HE._check("backups", "Backups", "bad", "Backups are off." + (HE.KEY_LOST if key_here else ""), [fix])
    # The loop writes checked_at every round, even when the listing fails; an old one means it has stopped or cannot reach
    # the backup location, so nothing it last reported (copies, lag) can be trusted.
    checked = HE._age_status(backup.get("checked_at"))
    if not backup.get("checked_at") and backup.get("listing_error"):
        # No listing has worked yet: the failures in a row are judged by when they began, by the same age rule.
        failing = backup.get("listing_failing_since") or backup.get("listing_failed_at")
        checked = HE._age_status(failing)
        if checked != "ok":
            return HE._check(
                "backups",
                "Backups",
                checked,
                f"Could not read the backup location since {HE._clock(failing)} ({backup['listing_error']}); it has "
                "never been read.",
                [fix],
            )
    if checked != "ok":
        return HE._check(
            "backups",
            "Backups",
            checked,
            f"Backup status not checked since {HE._clock(backup.get('checked_at'))}; the backup location may be unreachable.",
            [fix],
        )
    behind = HE._age_status(since) if mode == "remote" else "ok"
    reported_unsent = backup.get("unsent_files")
    unsent = reported_unsent if isinstance(reported_unsent, int) else 0
    if unsent > HE._unsent_limit():
        return HE._check(
            "backups",
            "Backups",
            "bad" if behind == "bad" else "warn",
            f"Backups are stuck: Litestream has {unsent:,} unsent files. Restart the server; if it continues, "
            "see the backup docs.",
            [fix],
        )
    if backup.get("listing_error"):
        # The last read failed (a first one too, with no check time yet). The age rule above turns it to Look, then
        # Broken, once it lasts past the warning time. Lag the last good read already saw still counts.
        if behind != "ok":
            return HE._check(
                "backups",
                "Backups",
                behind,
                f"Copies to {target or 'the remote'} have been behind the database since {HE._clock(since)}, and the "
                f"backup location could not be read at {HE._clock(backup.get('listing_failed_at') or HE.H.now())} "
                f"({backup['listing_error']}).",
                [fix],
            )
        return HE._check(
            "backups",
            "Backups",
            "unknown",
            f"Could not read the backup location at {HE._clock(backup.get('listing_failed_at') or HE.H.now())} "
            f"({backup['listing_error']}). Newest copy known: {HE._clock(last) if last else 'none'}.",
            [fix],
        )
    if mode == "remote" and not backup.get("checked_at"):
        return HE._check(
            "backups",
            "Backups",
            "unknown",
            "This server has not read its backup location yet, so whether copies arrive is not known.",
            [fix],
        )
    if mode in ("local-only", "local"):
        note = (
            " The credential key, which opens every saved credential, is only in this server's volumes too."
            if key_here
            else ""
        )
        if key_here and not key_copied:
            note += " It has not been copied to the backup volume yet."
        if uncopied:
            note += " " + HE._key_files_words(uncopied) + " not been copied to the backup volume yet."
        if settings.loopback:
            return HE._check(
                "backups",
                "Backups",
                "warn" if (key_here and not key_copied) or uncopied else "info",
                "Copies stay on this computer. Set a backup bucket in .env to keep copies elsewhere." + note,
                [fix],
            )
        return HE._check(
            "backups", "Backups", "warn", "Copies stay on this server only. A lost disk loses everything." + note, [fix]
        )
    if not last:  # `reason` says why there is no copy at all (replication.NO_RECENT_COPY)
        return HE._check(
            "backups",
            "Backups",
            "bad" if behind == "bad" else "warn",
            backup.get("reason") or "Set up, but nothing has been copied yet.",
            [fix],
        )
    if behind != "ok":
        return HE._check(
            "backups",
            "Backups",
            behind,
            f"Copies to {target or 'the remote'} have been behind the database since {HE._clock(since)}. The newest copy is "
            f"from {HE._clock(last)}.",
            [fix],
        )
    if key_here and not key_copied:
        return HE._check(
            "backups",
            "Backups",
            "warn",
            f"The database is copied to {target or 'a remote'}, but the credential key has not been. A database restored "
            "without it cannot open any saved credential. Check the server log for the backup warning.",
            [fix],
        )
    if uncopied:
        return HE._check(
            "backups",
            "Backups",
            "warn",
            f"The database is copied to {target or 'a remote'}, but {HE._key_files_words(uncopied)} not been. A "
            "database restored without them cannot open the GitHub App, directory sync or Slack secrets. Check "
            "the server log for the backup warning.",
            [fix],
        )
    return HE._check("backups", "Backups", "ok", f"Copied to {target or 'a remote'}.")


def _key_files_words(names: Any):
    return " and ".join(names) + (" has" if len(names) == 1 else " have")


SEALED_FIX = (
    "Copy {file} from the backup location (credential-key/{file}) into the data volume beside hub.sqlite, mode "
    "0600, and restart the server: `docker compose run --rm server restore --force` does it with the database. "
    "If no backup has it, {redo}."
)


def _sealed_secrets(c: Any, settings: Any, github: Any):
    """Secrets sealed with a key file beside the database (the GitHub App and directory sync credentials with
    github-app.key, every credential with credential.key) that this server cannot
    open: a restore or a move that left a key file behind. Read only: nothing here creates a key."""
    HE = _HE()
    import hashlib
    import hmac

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from . import credentials, directory
    from .credentials import legacy_key  # pyright: ignore[reportUnknownVariableType] - untyped module

    still_needs: dict[str, int] = {}  # {key file: rows only it opens}, under KMS

    def opens(key: bytes, row: Any, aad: bytes, legacy: Path | None = None):
        # Under KMS a row sealed before TICO_CREDENTIAL_KMS_KEY was set still opens with its key file (`legacy`),
        # and the next read re-seals it with the vault key (credentials.open_or_reseal). Health only looks, and counts
        # such rows so nobody deletes the file while it is still needed.
        # legacy_key: the file's 32 bytes, or None when it is absent or not a key
        candidates: tuple[bytes | None, ...] = (key, legacy_key(legacy) if legacy else None)
        for candidate in candidates:
            if candidate is None:  # AESGCM(None) raised and was skipped below; skipped here without the try
                continue
            try:
                AESGCM(candidate).decrypt(row["nonce"], row["ciphertext"], aad)
            except Exception:
                continue
            if candidate is not key and legacy is not None:  # the second candidate is set only when `legacy` is
                still_needs[legacy.name] = still_needs.get(legacy.name, 0) + 1
            return True
        return False

    def table(name: Any):
        return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()

    problems, fixes = cast("list[Any]", []), cast("list[Any]", [])
    try:
        app = github.row(c) if github else None
        sources = (
            list(c.execute("SELECT * FROM directory_credentials")) if github and table("directory_credentials") else []
        )
        kms = bool(settings.credential_kms_key and github and github.vault is not None)
        vault = c.execute("SELECT kms_key,wrapped_key FROM credential_keys WHERE id='v1'").fetchone()
        if kms and not vault:
            return None  # the first save makes the vault's key; a Health read must not ask KMS for one
        if app or sources:
            key = github.secret_key(c, create=False)
            lost: list[Any] = []
            legacy = github.key_file() if kms else None
            if app and not (key and opens(key, app, b"tico-github-app:v1", legacy)):
                lost.append("The GitHub App's private key and webhook secret")
            if sources and not (
                key and all([opens(key, r, cast(Any, directory).AAD + r["source"].encode(), legacy) for r in sources])
            ):
                lost.append("the directory sync credentials" if lost else "The directory sync credentials")
            if lost:
                problems.append(
                    " and ".join(lost)
                    + " cannot be decrypted: "
                    + (
                        "github-app.key is missing."
                        if key is None
                        else "they were sealed with another key (github-app.key from before TICO_CREDENTIAL_KMS_KEY was set, "
                        "which is no longer on the data volume?)."
                        if kms
                        else "github-app.key does not open them."
                    )
                )
                fixes.append(
                    HE.SEALED_FIX.format(
                        file="github-app.key",
                        redo="disconnect GitHub and connect it again, or save "
                        "the directory sync credentials again, and confirm replacing the lost key: "
                        "Tico drops the GitHub App and every directory source's credentials sealed "
                        "with it, and you enter them again"
                        if key is None
                        else "disconnect GitHub and connect it again, and save the directory sync credentials again",
                    )
                )
        if vault and vault["kms_key"] == cast(Any, credentials).LOCAL and not settings.credential_kms_key:
            path = settings.db_path.parent / cast(Any, credentials).KEY_FILE
            data = path.read_bytes() if path.is_file() else None
            if data is None or not hmac.compare_digest(
                hmac.new(data, cast(Any, credentials).KEY_CHECK, hashlib.sha256).digest(), bytes(vault["wrapped_key"])
            ):
                problems.append(
                    "Saved credentials cannot be decrypted: credential.key "
                    + ("is missing." if data is None else "does not belong to this database.")
                )
                fixes.append(
                    HE.SEALED_FIX.format(file="credential.key", redo="add each credential again (Credentials)")
                )
    except HE.Problem:
        return None  # a KMS key that cannot be reached is the credential_kms check's to report
    fix = [
        HE._fix(
            "Restore the key files", "https://github.com/ticoteam/tico/blob/main/docs/install.md#backups-and-restore"
        )
    ]
    needed = ""
    if still_needs:
        counts: list[Any] = []
        for name, n in sorted(still_needs.items()):  # "2 secrets still need github-app.key"
            noun = ("secret " if n == 1 else "secrets ") if not counts else ""
            counts.append(f"{n} {noun}still {'needs' if n == 1 else 'need'} {name}")
        needed = (
            " and ".join(counts) + ": sealed before TICO_CREDENTIAL_KMS_KEY was set, each is re-sealed with the KMS "
            "key the first time it is used. Keep " + (" and ".join(sorted(still_needs))) + " (and the backup's copy) "
            "until this clears."
        )
    if not problems:
        return HE._check("sealed_secrets", "Stored secrets", "info", needed, fix) if needed else None
    return HE._check(
        "sealed_secrets",
        "Stored secrets",
        "warn",
        " ".join(problems + fixes + ([needed] if needed else cast("list[Any]", []))),
        fix,
    )


KEY_LOST = " The credential key, which opens every saved credential, is on this server's disk only."


def _signin(settings: Any):
    HE = _HE()
    kind: str = settings.proxy_kind  # config.Settings.proxy_kind: the proxy's name, "" without one
    if kind:
        return HE._check("signin", "Sign-in", "ok", "People sign in through " + HE.PROXIES.get(kind, kind) + ".")
    if settings.loopback or settings.local_signin:
        return HE._check("signin", "Sign-in", "ok", "Local sign-in on this computer.")
    return HE._check(
        "signin",
        "Sign-in",
        "warn",
        "No identity proxy is configured for this address, so people cannot sign in safely.",
        [HE._fix("Sign-in settings", "https://github.com/ticoteam/tico/blob/main/docs/install.md#sign-in")],
    )


def _server_settings(c: Any, settings: Any):
    HE = _HE()
    checks: list[Any] = []
    if settings.block_external_invites or HE.os.environ.get("TICO_BLOCK_EXTERNAL_INVITES") == "1":
        active = settings.block_external_invites
        checks.append(
            HE._check(
                "external_invites",
                "Outside calendar invites",
                "ok" if active else "warn",
                "Blocked for bots through the calendar Tool."
                if active
                else "TICO_BLOCK_EXTERNAL_INVITES=1 was requested but is not active. Recreate the server with the "
                "release's compose.yaml and check its environment.",
                []
                if active
                else [HE._fix("Calendar settings", "https://github.com/ticoteam/tico/blob/main/docs/mail.md")],
            )
        )
    key = settings.credential_kms_key.strip() or HE.os.environ.get("TICO_CREDENTIAL_KMS_KEY", "").strip()
    row = c.execute("SELECT kms_key FROM credential_keys WHERE id='v1'").fetchone()
    stored = row["kms_key"] if row else ""
    if key or (stored and stored != "local"):
        active = bool(key and key == settings.credential_kms_key and stored == key)
        summary = (
            "The credential key is wrapped with the configured AWS KMS key."
            if active
            else "TICO_CREDENTIAL_KMS_KEY was requested but is not active. Recreate the server with the release's "
            "compose.yaml and check its environment."
            if key and not settings.credential_kms_key.strip()
            else "AWS KMS was requested but no credential key has been wrapped yet. Saving a credential will wrap it; "
            "check the server's AWS credentials, region and KMS permissions if saving fails."
            if key and not stored
            else "AWS KMS was requested but credentials still use the local key. The next credential save or read will "
            "wrap that same key; check the server's AWS credentials, region and KMS permissions if it fails."
            if key and stored == "local"
            else "Credentials use a different AWS KMS key than the server configuration. Restore the original "
            "TICO_CREDENTIAL_KMS_KEY in .env and recreate the server."
        )
        checks.append(
            HE._check(
                "credential_kms",
                "Credential encryption",
                "ok" if active else "warn",
                summary,
                [HE._fix("Credential settings", "https://github.com/ticoteam/tico/blob/main/docs/credential-vault.md")],
            )
        )
    return checks


def storage_settings(c: Any, settings: Any):
    """The storage files go to: Tico file hosting while it is on (backend/tico_storage.py), else the company's own
    bucket when the owner set one (backend/company_storage.py)."""
    from .blobs import Location
    from .company_storage import active_location  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .tico_storage import active_location as hosting  # pyright: ignore[reportUnknownVariableType] - untyped module

    place = cast(Any, hosting)(c) or cast(Any, active_location)(c)
    return Location(settings, place["bucket"], place["prefix"], place["region"], keys=True) if place else settings


def storage_view(c: Any, settings: Any) -> Any:
    HE = _HE()
    settings = HE.storage_settings(c, settings)
    usage = c.execute(
        "SELECT COUNT(*) AS files,COALESCE(SUM(size),0) AS bytes FROM "
        "(SELECT digest,MAX(size) AS size FROM blobs GROUP BY digest)"
    ).fetchone()
    row = c.execute("SELECT detail FROM service_health WHERE service='blob-copy'").fetchone()
    detail = HE.json.loads(row["detail"] or "{}") if row else cast("dict[Any, Any]", {})
    row = c.execute("SELECT detail FROM service_health WHERE service='blob-s3'").fetchone()
    write_detail = HE.json.loads(row["detail"] or "{}") if row else cast("dict[Any, Any]", {})
    location = settings.blob_bucket + ("/" + settings.blob_prefix if settings.blob_prefix else "")
    credentials = write_detail.get("credentials") if write_detail.get("location") == location else None
    return {
        "mode": "s3" if settings.blob_bucket else "local",
        "bucket": settings.blob_bucket,
        **(
            {"credentials": credentials}
            if credentials in ("keys", "backup", "role", "company")
            else cast("dict[Any, Any]", {})
        ),
        "region": HE.blob_s3.region(settings) or "",
        "files": usage["files"],
        "bytes": usage["bytes"],
        "copy": {key: detail.get(key, 0) for key in ("done", "total", "failed")},
    }
