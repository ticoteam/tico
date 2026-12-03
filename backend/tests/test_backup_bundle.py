"""Restore complete API-owned sources from independent binary backup copies."""

import hashlib
import json
import stat

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend import backup as backup_module
from backend.backup import blob_inventory, restore_bundle
from backend.blobs import Blobs
from backend.operations import backup
from backend.store import Problem
from backend.tests.helpers.api import headers, post, setup_attempt  # noqa: F401
from backend.tests.helpers.backup_bundle import ObjectStore, bundle, target
from backend.tests.helpers.cloudwatch import CloudWatch


def sources(api):
    note = api.post(
        "/api/notes",
        data={"text": "Private attachment to recover"},
        files={"files": ("draft.txt", b"Exact private draft")},
        headers=headers("ben-test"),
    ).json()
    payload = b"\x03\x00" * 16000
    rid = api.post(
        "/api/v2/meetings/import",
        data={"title": "Recover source media", "notes": "Keep typed notes", "transcript": "Ana: Keep this call."},
        files={"files": ("call.m4a", payload)},
        headers=headers(),
    ).json()["id"]
    return note, rid, payload


def test_restore_from_independent_objects_preserves_private_sources_and_fences_bots(api, tmp_path):
    note, rid, audio = sources(api)
    machine, _, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "before-loss"}, machine["token"])
    s3 = ObjectStore()
    report = bundle(api, s3)
    assert report["objects"] == 2 and report["object_bytes"] == len(audio) + len(b"Exact private draft")
    assert len([slot for slot in s3.gets if slot[1].startswith("recovery/")]) == 2
    # The database is verified from what S3 recorded on receipt, never downloaded again.
    assert ("backup-bucket", report["key"]) in s3.heads and ("backup-bucket", report["key"]) not in s3.gets
    # Make the live store unavailable without deleting any source files.
    api.app.state.blobs.directory.rename(tmp_path / "unavailable-live-files")
    settings = target(tmp_path)
    recovered = restore_bundle("backup-bucket", report["key"], settings, s3)
    assert recovered["verified"] and recovered["fenced_attempts"] == 1 and recovered["objects"] == 2
    assert stat.S_IMODE(settings.db_path.stat().st_mode) == 0o600
    settings.test_identities = api.app.state.store.settings.test_identities
    with TestClient(create_app(settings)) as restored:
        file_url = note["attachments"][0]["url"]
        assert restored.get(file_url, headers=headers("ben-test")).content == b"Exact private draft"
        assert restored.get(file_url, headers=headers("cara-test")).status_code == 403
        record = restored.get("/api/meetings/" + rid, headers=headers()).json()
        assert record["notes"] == "Keep typed notes" and record["attachments"][0]["name"] == "call.m4a"
        assert restored.get("/api/v2/runners", headers=headers(machine["token"])).status_code == 401
        inventory = blob_inventory(settings.db_path)
        assert audio in [restored.app.state.blobs.get(item["sha256"]) for item in inventory]


def test_incomplete_source_never_publishes_manifest_or_advances_backup_health(api):
    sources(api)
    with api.app.state.store.read() as c:
        digest = c.execute("SELECT digest FROM blobs ORDER BY size LIMIT 1").fetchone()[0]
    (api.app.state.blobs.directory / Blobs.key(digest)).write_bytes(b"Corrupt test content")
    s3, metrics = ObjectStore(), CloudWatch()
    with pytest.raises((Problem, RuntimeError)):
        backup(api.app.state.store, s3, metrics, "backup-bucket")
    assert not any(key.endswith(".manifest.json") for _, key in s3.objects)
    with api.app.state.store.read() as c:
        row = c.execute("SELECT * FROM service_health WHERE service='backup'").fetchone()
        assert row["last_succeeded_at"] is None and row["last_error"]
    assert metrics.points("BackupSucceeded") == [0]


def test_corrupt_backups_fail_before_creating_restored_database(api, tmp_path):
    sources(api)
    s3 = ObjectStore()
    bundle(api, s3)
    slot = next(slot for slot in s3.objects if slot[1].startswith("recovery/"))
    s3.objects[slot] = b"Corrupted independent backup"
    settings = target(tmp_path)
    with pytest.raises(Problem):
        restore_bundle("backup-bucket", "backups/test.sqlite", settings, s3)
    assert not settings.db_path.exists()


def test_backup_detects_corruption_during_independent_download(api):
    sources(api)
    s3 = ObjectStore()

    def corrupt(slot):
        if slot[1].startswith("recovery/"):
            s3.objects[slot] = b"Storage returned wrong bytes"

    s3.after_put = corrupt
    with pytest.raises(Problem, match="integrity"):
        bundle(api, s3)
    assert not any(key.endswith(".manifest.json") for _, key in s3.objects)


KEY_NAMES = ("credential.key", "github-app.key")


def hand_run_backup(api, s3, monkeypatch, key="backups/hand.sqlite"):
    """`python -m backend.manage backup`, with the fake object store in place of S3."""
    import json

    import boto3

    from backend import manage

    settings = api.app.state.store.settings
    monkeypatch.setattr(boto3, "client", lambda name, *a, **k: s3 if name == "s3" else pytest.fail(name))
    manage.main(
        [
            "backup",
            str(settings.db_path),
            "--bucket",
            "backup-bucket",
            "--key",
            key,
            "--blob-dir",
            str(api.app.state.blobs.directory),
        ]
    )


def test_a_hand_run_backup_carries_the_key_files_and_restore_brings_them_back(api, tmp_path, monkeypatch, capsys):
    sources(api)
    data = api.app.state.store.settings.db_path.parent
    keys = {name: bytes([i + 1]) * 32 for i, name in enumerate(KEY_NAMES)}
    for name, value in keys.items():
        (data / name).write_bytes(value)
    (data / "slack.key").write_bytes(b"\x03" * 32)  # an older install's: never carried now
    s3 = ObjectStore()
    hand_run_backup(api, s3, monkeypatch)
    report = capsys.readouterr().out
    assert all(name in report for name in KEY_NAMES) and not any(value.hex() in report for value in keys.values())
    assert "slack.key" not in report
    # An older bundle's slack.key is still put back: the first start moves the Slack tokens it seals into the vault.
    manifest = json.loads(s3.objects[("backup-bucket", "backups/hand.sqlite.manifest.json")])
    old = {"key": "backups/hand.sqlite.keys/slack.key", "sha256": hashlib.sha256(b"\x03" * 32).hexdigest()}
    s3.objects[("backup-bucket", old["key"])] = b"\x03" * 32
    s3.objects[("backup-bucket", "backups/hand.sqlite.manifest.json")] = json.dumps(
        {**manifest, "key_files": {**manifest["key_files"], "slack.key": old}}
    ).encode()
    settings = target(tmp_path)
    recovered = restore_bundle("backup-bucket", "backups/hand.sqlite", settings, s3)
    assert recovered["key_files"] == {name: "restored" for name in (*KEY_NAMES, "slack.key")}
    for name, value in keys.items():
        path = settings.db_path.parent / name
        assert path.read_bytes() == value and stat.S_IMODE(path.stat().st_mode) == 0o600
    # A bundle restored again beside the same keys keeps them; a different key there is never overwritten.
    again = target(tmp_path / "again")
    again.db_path.parent.mkdir(parents=True)
    (again.db_path.parent / "github-app.key").write_bytes(b"\x09" * 32)
    with pytest.raises(ValueError, match="github-app.key"):
        restore_bundle("backup-bucket", "backups/hand.sqlite", again, s3)
    assert not again.db_path.exists() and (again.db_path.parent / "github-app.key").read_bytes() == b"\x09" * 32
    assert not (again.db_path.parent / "credential.key").exists()


def test_an_older_bundle_with_the_slack_row_carries_slack_key_and_a_restore_moves_the_tokens(
    api, tmp_path, monkeypatch
):
    """A database whose Slack row is not moved yet (an older one, restored and not started since): its bundle still
    carries slack.key. The restore migrates before it puts the key files back, so the row is left; the gateway's first
    read opens it with slack.key and moves it into the vault."""
    import os

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from backend.modules.channels.slack import slack_app
    from backend.credentials import Vault
    from backend.store import Store

    sources(api)
    store = api.app.state.store
    data = store.settings.db_path.parent
    old = os.urandom(32)
    (data / "slack.key").write_bytes(old)
    nonce = os.urandom(12)
    sealed = AESGCM(old).encrypt(
        nonce, b'{"bot_token":"xoxb-old-0000000000","app_token":"xapp-old"}', slack_app.OLD_AAD
    )
    with store.transaction() as c:
        c.execute(
            "CREATE TABLE slack_credentials(id TEXT PRIMARY KEY, ciphertext BLOB NOT NULL, nonce BLOB NOT NULL, "
            "team_id TEXT NOT NULL DEFAULT '', app_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, "
            "created_by TEXT NOT NULL)"
        )
        c.execute(
            "INSERT INTO slack_credentials VALUES('app',?,?,'T0OLD','A0OLD','2026-11-01T00:00:00Z','human:ana')",
            (sealed, nonce),
        )
        c.execute("DELETE FROM schema_migrations WHERE version='20261117075941_slack_tokens_into_vault'")
    s3 = ObjectStore()
    hand_run_backup(api, s3, monkeypatch)
    settings = target(tmp_path)
    recovered = restore_bundle("backup-bucket", "backups/hand.sqlite", settings, s3)
    assert recovered["key_files"]["slack.key"] == "restored"
    restored = Store(settings)
    stored = slack_app.load(restored, Vault(restored))
    assert stored and (stored["bot_token"], stored["team_id"]) == ("xoxb-old-0000000000", "T0OLD")
    with restored.read() as c:
        assert not c.execute("SELECT 1 FROM slack_credentials").fetchone()  # moved: slack.key is not carried again
    assert "slack.key" not in backup_module.read_key_files(settings.db_path.parent, settings.db_path)


def test_a_hand_run_backup_carries_only_the_key_files_present_and_refuses_a_broken_one(api, tmp_path, monkeypatch):
    sources(api)
    data = api.app.state.store.settings.db_path.parent
    (data / "github-app.key").write_bytes(b"\x05" * 32)
    s3 = ObjectStore()
    hand_run_backup(api, s3, monkeypatch)
    settings = target(tmp_path)
    assert restore_bundle("backup-bucket", "backups/hand.sqlite", settings, s3)["key_files"] == {
        "github-app.key": "restored"
    }
    assert not (settings.db_path.parent / "credential.key").exists()
    # A key file that is not 32 bytes is no key: the bundle is not published rather than carry it.
    (data / "credential.key").write_bytes(b"short")
    with pytest.raises(RuntimeError, match="credential.key"):
        hand_run_backup(api, s3, monkeypatch, key="backups/broken.sqlite")
    assert ("backup-bucket", "backups/broken.sqlite.manifest.json") not in s3.objects
    # A tampered key copy in the bucket fails the restore before the database is made.
    s3.objects[("backup-bucket", "backups/hand.sqlite.keys/github-app.key")] = b"\x06" * 32
    other = target(tmp_path / "tampered")
    with pytest.raises(RuntimeError, match="github-app.key"):
        restore_bundle("backup-bucket", "backups/hand.sqlite", other, s3)
    assert not other.db_path.exists() and not (other.db_path.parent / "github-app.key").exists()


def test_a_bundle_carries_no_key_file_once_kms_holds_the_key_and_the_key_files_are_retired(api, tmp_path, monkeypatch):
    sources(api)
    data = api.app.state.store.settings.db_path.parent
    (data / "github-app.key").write_bytes(b"\x05" * 32)  # a leftover file: never carried now
    with api.app.state.store.transaction() as c:
        c.executemany(
            "INSERT OR REPLACE INTO registry_metadata VALUES(?,?)",
            [("vault:rotated-at", "2026-11-18T10:00:00Z"), ("vault:key-files-retired", "2026-11-18T10:00:01Z")],
        )
    # Retired but no KMS key set: the files are what opens the secrets, so they are still carried.
    monkeypatch.delenv("TICO_CREDENTIAL_KMS_KEY", raising=False)
    assert set(backup_module.read_key_files(data, api.app.state.store.settings.db_path)) == {"github-app.key"}
    monkeypatch.setenv("TICO_CREDENTIAL_KMS_KEY", "arn:aws:kms:eu-west-1:000000000000:key/synthetic")
    s3 = ObjectStore()
    hand_run_backup(api, s3, monkeypatch)
    manifest = json.loads(s3.objects[("backup-bucket", "backups/hand.sqlite.manifest.json")])
    assert "key_files" not in manifest
    assert not any(".keys/" in key for _, key in s3.objects)
    # A broken leftover is not an error either: it is not read.
    (data / "credential.key").write_bytes(b"short")
    hand_run_backup(api, s3, monkeypatch, key="backups/after.sqlite")
    settings = target(tmp_path)
    assert restore_bundle("backup-bucket", "backups/after.sqlite", settings, s3)["key_files"] == {}
    assert not any((settings.db_path.parent / name).exists() for name in KEY_NAMES)
