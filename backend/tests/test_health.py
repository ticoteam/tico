"""Health: every check is computed from live state, and people who are not administrators see counts only."""

import json
import re

import pytest

from backend import health, health_fleet, health_github, health_server
from backend import models_preset, releases, replication, runner_online
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.getting_started import SIGNED_IN, add_bot, enrolled, heartbeat  # noqa: F401
from backend.tests.helpers.onboarding import as_person, environment, signed_in  # noqa: F401
from backend.enqueue import enqueue_stored
from backend.tests.usage_rows import segment
from backend import bot_settings as BS
from backend.tests.helpers.health import health_of
from backend.tests.helpers.gateway_connection import KEY, delete, fake_gateway, save, setup
from backend.tests.helpers.onboarding import TOKEN


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(releases, "CHECKER", releases.Checker())
    monkeypatch.setenv("TICO_UPDATE_CHECK", "off")


def with_backup(monkeypatch, backup):
    if backup:
        monkeypatch.setattr(replication, "status", lambda: backup)


def test_all_good(environment, monkeypatch):
    api = environment()
    runner = enrolled(api)
    heartbeat(api, runner, seconds_ago=5, runtimes=SIGNED_IN)
    with_backup(monkeypatch, {"mode": "remote", "last_replicated_at": H.now(), "target_kind": "s3"})
    health.record_never_stuck(api.app.state.store)  # the hourly reading
    body, checks = health_of(api)
    assert {k: v["status"] for k, v in checks.items() if k != "signin"} == {
        "version": "ok",
        "claimed_oks": "ok",
        "computers": "ok",
        "models": "ok",
        "waiting": "ok",
        "queue": "ok",
        "github": "info",
        "backups": "ok",
        "failed": "ok",
        "stalled_runs": "ok",
        "never_stuck": "ok",
        "turns:" + body["computers"][0]["id"]: "ok",
    }
    assert body["computers"][0]["online"] and body["computers"][0]["runtimes"][0]["ready"]


def test_an_offline_computer_holds_its_bots(environment):
    api = environment()
    runner = enrolled(api)
    add_bot(api, "helper")
    heartbeat(api, runner, seconds_ago=600, runtimes=SIGNED_IN)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('helper',?,1,?,'t')",
            (runner, H.now()),
        )
    body, checks = health_of(api)
    assert checks["computers"]["status"] == "bad" and checks["waiting"]["status"] == "bad"
    assert body["waiting"][0]["bot"] == "helper" and body["waiting"][0]["reason"] == "computer_offline"
    assert body["computers"][0]["last_seen_at"]
    # A second computer that is up makes it a warning, not an outage.
    heartbeat(api, runner, seconds_ago=5, runtimes=SIGNED_IN)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) "
            "SELECT 'r2','Old laptop',owner_id,'h2',created_at FROM runners WHERE id=?",
            (runner,),
        )
        c.execute("UPDATE runner_states SET last_seen_at=? WHERE runner_id='r2'", (H.shift(H.now(), hours=-2),))
    body, checks = health_of(api)
    assert checks["computers"]["status"] == "warn" and "Old laptop" in checks["computers"]["summary"]


def silent_computer(api, seconds_ago):
    """A computer enrolled for riley, holding one queued request for its bot, last heard from `seconds_ago`."""
    runner = enrolled(api)
    add_bot(api, "helper")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET owner_id='riley' WHERE id=?", (runner,))
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('helper',?,1,?,'t')",
            (runner, H.now()),
        )
        # A chat message in a conversation, as the product writes them: it queues its job, and Pipeline counts it.
        c.execute("INSERT INTO conversations(id,kind,participants,created_at) VALUES('cv1','chat','[]',?)", (H.now(),))
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,created_at) "
            "VALUES('m1','cv1','human:ana','bot:helper','chat','hi',?)",
            (H.now(),),
        )
        enqueue_stored(c, 'm1')
    heartbeat(api, runner, seconds_ago=seconds_ago, runtimes=SIGNED_IN)
    return runner


def machine_issue(api, headers):
    return next(i for i in api.get("/api/status", headers=headers).json()["health_issues"] if i["kind"] == "machine")


def test_a_computer_silent_with_work_queued_goes_to_its_owner(environment):
    from backend.tests.helpers.people_access import person_headers

    api = environment()
    runner = silent_computer(api, 300)
    riley, quinn, owner = person_headers(api, "riley"), as_person(api, "quinn"), signed_in()
    # A few minutes offline is a blip that clears itself.
    assert (
        machine_issue(api, riley)["title"] == "Owner Mac is offline" and not machine_issue(api, riley)["needs_person"]
    )
    # Past ten minutes with work queued it is an outage: said on Health, nobody interrupted yet.
    heartbeat(api, runner, seconds_ago=700, runtimes=SIGNED_IN)
    issue = machine_issue(api, riley)
    assert issue["title"] == "Owner Mac offline" and issue["severity"] == "error" and not issue["needs_person"]
    body, checks = health_of(api)
    assert (
        checks["waiting"]["status"] == "bad"
        and "Owner Mac has not checked in for 11 minutes" in checks["waiting"]["summary"]
    )
    assert body["stuck"][0]["why"].startswith("Owner Mac has not checked in for 11 minutes")
    # Past thirty, the person who enrolled it has it in Needs you; nobody else does while they are here.
    heartbeat(api, runner, seconds_ago=1900, runtimes=SIGNED_IN)
    assert machine_issue(api, riley)["needs_person"] and machine_issue(api, riley)["action"]
    assert not machine_issue(api, quinn)["needs_person"] and not machine_issue(api, owner)["needs_person"]
    # Once they have left, the company owner is the one asked.
    assert api.post("/api/v2/humans/riley", json={"left": True}, headers=owner).status_code == 200
    assert machine_issue(api, owner)["needs_person"]


def test_a_computer_stops_on_all_its_queued_work_not_what_the_viewer_may_read(environment, monkeypatch):
    from backend import bot_rows
    from backend.tests.helpers.people_access import person_headers

    api = environment()
    silent_computer(api, 1900)
    monkeypatch.setattr(
        bot_rows,
        "job_queues",  # someone else's private request
        lambda c, who, bots, now=None: {b: {"queued": 0, "uncertain": 0} for b in bots},
    )
    issue = machine_issue(api, person_headers(api, "riley"))
    assert issue["title"] == "Owner Mac offline" and issue["needs_person"]


def test_backups_are_judged_by_how_long_they_have_been_behind_not_by_the_copy_age(environment, monkeypatch):
    api = environment()
    old = H.shift(H.now(), hours=-30)
    # A quiet database: its newest copy is a day old, and nothing is behind it.
    with_backup(monkeypatch, {"mode": "remote", "last_replicated_at": old, "behind_since": None, "target_kind": "s3"})
    assert health_of(api)[1]["backups"]["status"] == "ok"
    with_backup(monkeypatch, {"mode": "remote", "last_replicated_at": old, "behind_since": old, "target_kind": "s3"})
    assert health_of(api)[1]["backups"]["status"] == "bad"
    with_backup(monkeypatch, {"mode": "off"})
    assert health_of(api)[1]["backups"]["status"] == "bad"


def test_lag_is_judged_by_how_long_it_has_lasted_against_the_sync_interval(monkeypatch):
    from types import SimpleNamespace

    from backend import health

    remote = SimpleNamespace(loopback=False)
    status_at = lambda minutes: health._backups(
        {
            "backup": {
                "mode": "remote",
                "target_kind": "s3",
                "last_replicated_at": H.now(),
                "behind_since": H.shift(H.now(), minutes=-minutes),
            }
        },
        remote,
    )["status"]
    monkeypatch.delenv("TICO_BACKUP_SYNC_INTERVAL", raising=False)
    assert [status_at(m) for m in (5, 15, 120)] == ["ok", "warn", "bad"]
    # Ten sync intervals is the warning time: ten minutes at 1m, a hundred minutes at 10m.
    monkeypatch.setenv("TICO_BACKUP_SYNC_INTERVAL", "10m")
    assert [status_at(m) for m in (30, 90, 110)] == ["ok", "ok", "bad"]


def test_a_replica_with_no_database_file_says_copies_are_not_arriving():
    from types import SimpleNamespace

    from backend import health, replication

    backup = {"mode": "remote", "target_kind": "s3", "last_replicated_at": None, "reason": replication.NO_RECENT_COPY}
    check = health._backups({"backup": backup}, SimpleNamespace(loopback=False))
    assert check["status"] == "warn" and check["summary"] == replication.NO_RECENT_COPY
    assert (
        health._backups({"backup": {"mode": "remote", "last_replicated_at": None}}, SimpleNamespace(loopback=False))[
            "summary"
        ]
        == "Set up, but nothing has been copied yet."
    )
    behind = {**backup, "behind_since": H.shift(H.now(), hours=-2)}
    assert health._backups({"backup": behind}, SimpleNamespace(loopback=False))["status"] == "bad"


def test_a_pile_up_of_local_files_is_a_stuck_backup():
    from types import SimpleNamespace

    from backend import health

    remote = {"mode": "remote", "target_kind": "s3", "last_replicated_at": H.now()}
    check = lambda **extra: health._backups({"backup": {**remote, **extra}}, SimpleNamespace(loopback=False))
    assert check(unsent_files=1000)["status"] == "ok"
    stuck = check(unsent_files=27914)
    assert stuck["status"] == "warn" and "27,914 unsent files" in stuck["summary"] and stuck["fixes"]
    assert check(unsent_files=27914, behind_since=H.shift(H.now(), hours=-3))["status"] == "bad"


def test_others_see_counts_not_details(environment):
    api = environment()
    runner = enrolled(api)
    heartbeat(api, runner, seconds_ago=600)
    body, checks = health_of(api, as_person(api, "quinn"))
    assert body["audience"] == "human" and body["computers"] == [] and body["waiting"] == []
    assert set(checks) == {"computers", "waiting", "queue", "failed", "stalled_runs", "never_stuck"}
    assert all(not row["fixes"] for row in checks.values())
    assert "helper" not in checks["waiting"]["summary"]


def test_a_bot_reads_computers_and_failed_runs_without_admin_detail(environment):
    api = environment()
    runner = enrolled(api)
    heartbeat(api, runner, seconds_ago=5, runtimes=SIGNED_IN)
    add_bot(api, "qa")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO agents(bot,harness,token_hash,created_at,created_by) VALUES('qa','hermes','x',?,'human:ana')",
            (H.now(),),
        )
    api.app.state.store.settings.test_identities["qa-bot"] = Identity("bot:qa", "bot", agent="hermes")
    body, checks = health_of(api, signed_in("qa-bot"))
    assert body["audience"] == "bot" and "storage" not in body
    assert body["computers"][0]["online"] and set(body["computers"][0]) == {
        "id",
        "label",
        "online",
        "resting",
        "last_seen_at",
        "platform",
        "disk",
        "update",
        "turn_counts",
        "turn_summary",
    }
    assert body["failures"] == [] and set(checks) == {
        "computers",
        "waiting",
        "queue",
        "failed",
        "stalled_runs",
        "never_stuck",
        "turns:" + body["computers"][0]["id"],
    }
    assert api.get("/api/v2/health/issues", headers=signed_in("qa-bot")).status_code == 200


def test_agent_ops_reads_health_and_every_computer_as_an_admin_does(environment):
    # Agent Ops fixes what Health finds, so it checks versions, models and computers itself, never the reduced bot view.
    api = environment()
    runner = enrolled(api)
    heartbeat(api, runner, seconds_ago=5, runtimes=SIGNED_IN)
    slug = H.FLEET_MAINTAINER
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE id=?", (slug,))
        c.execute(
            "INSERT INTO agents(bot,harness,token_hash,created_at,created_by) VALUES(?,'hermes','x',?,'human:ana')",
            (slug, H.now()),
        )
    api.app.state.store.settings.test_identities["ops-bot"] = Identity("bot:" + slug, "bot", agent="hermes")
    owner, owner_checks = health_of(api)
    body, checks = health_of(api, signed_in("ops-bot"))
    assert body["audience"] == "admin" and "storage" not in body  # the owner's storage settings stay the owner's
    assert set(checks) == set(owner_checks) and body["computers"] == owner["computers"]
    issues = api.get("/api/v2/health/issues", headers=signed_in("ops-bot")).json()
    (computer,) = issues["computers"]
    assert computer["id"] == runner and "readiness" in computer and "owner_id" in computer


def test_a_low_disk_check_names_the_computers_own_clean_up(environment):
    """The runner reports the clean-up it ran by itself (runner-rs/src/disk_clean.rs); the server takes the field and
    the disk warning says what it freed, for the bot and person who look next."""
    from backend.models import StructuredReadiness

    api = environment()
    runner = enrolled(api)
    gb = 1024**3
    cleanup = {
        "at": "2026-11-06T08:03:00+00:00",
        "free_before_bytes": gb // 5,
        "free_after_bytes": 2 * gb,
        "low_bytes": 15 * gb,
        "freed_bytes": 2 * gb,
        "still_low": True,
        "classes": [{"kind": "tmp", "count": 4, "bytes": gb}, {"kind": "finished_task_cache", "count": 2, "bytes": gb}],
    }
    report = StructuredReadiness.model_validate(
        {
            "schema_version": 1,
            "runtimes": {},
            "bots": {},
            "disk": {"total_bytes": 100 * gb, "free_bytes": 2 * gb},
            "disk_cleanup": cleanup,
        }
    ).model_dump()
    assert report["disk_cleanup"]["classes"][0] == {"kind": "tmp", "count": 4, "bytes": gb}
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=?, readiness=? WHERE runner_id=?",
            (H.now(), json.dumps(report), runner),
        )
    body, checks = health_of(api)
    assert "freed 2.0 GB" in checks["disk:" + runner]["summary"]
    assert body["computers"][0]["disk"]["cleanup"]["freed_bytes"] == 2 * gb


def test_health_counts_each_bots_session_worktrees_and_their_size_per_computer(environment):
    """A QA bot's disk filled with 68 session worktrees (102 GB) and nothing said so. The runner reports each bot's
    session worktrees and their size (runner-rs/src/session_sizes.rs); Health shows them on the computer's disk row,
    warns when one bot holds more than the documented 30 or a quarter of the disk, and the disk warning names it."""
    from backend.models import StructuredReadiness

    api = environment()
    runner = enrolled(api)
    gb = 1024**3
    add_bot(api, "acme-qa")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET display_name='Acme QA' WHERE slug='acme-qa'")
        qa = c.execute("SELECT id FROM bots WHERE slug='acme-qa'").fetchone()["id"]
    sessions = {
        "at": "2026-11-27T06:00:00+00:00",
        "bots": {qa: {"count": 68, "bytes": 102 * gb}, "ghost": {"count": 2, "bytes": gb}},
    }
    report = StructuredReadiness.model_validate(
        {
            "schema_version": 1,
            "runtimes": {},
            "bots": {},
            "disk": {"total_bytes": 157 * gb, "free_bytes": 3 * gb},
            "session_worktrees": sessions,
        }
    ).model_dump()
    assert report["session_worktrees"]["bots"][qa] == {"count": 68, "bytes": 102 * gb}
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=?, readiness=? WHERE runner_id=?",
            (H.now(), json.dumps(report), runner),
        )
    body, checks = health_of(api)
    rows = body["computers"][0]["disk"]["session_worktrees"]
    assert rows[0] == {"bot": qa, "name": "Acme QA", "count": 68, "bytes": 102 * gb}
    assert [row["bot"] for row in rows] == [qa, "ghost"]  # largest first
    pile = checks["session_worktrees:" + runner + ":" + qa]
    assert pile["status"] == "warn"
    assert "Acme QA has 68 session worktrees" in pile["summary"] and "102.0 GB" in pile["summary"]
    assert "session_worktrees:" + runner + ":ghost" not in checks  # 2 worktrees, 1 GB: no pile-up
    assert "Acme QA's 68 session worktrees take 102.0 GB" in checks["disk:" + runner]["summary"]

    # A bot reading Health sees the computer's disk, not what each other bot keeps on it.
    add_bot(api, "reader")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO agents(bot,harness,token_hash,created_at,created_by) VALUES('reader','hermes','x',?,'human:ana')",
            (H.now(),),
        )
    api.app.state.store.settings.test_identities["reader-bot"] = Identity("bot:reader", "bot", agent="hermes")
    as_bot, _ = health_of(api, signed_in("reader-bot"))
    assert as_bot["audience"] == "bot"
    assert as_bot["computers"][0]["disk"]["total_bytes"] == 157 * gb
    assert "session_worktrees" not in as_bot["computers"][0]["disk"]

    # A size no computer has is refused at the door, and one stored by an older server is left out of Health
    # instead of breaking its arithmetic.
    from pydantic import ValidationError

    huge = 10**320
    with pytest.raises(ValidationError):
        StructuredReadiness.model_validate(
            {**report, "session_worktrees": {"at": "x", "bots": {qa: {"count": 1, "bytes": huge}}}}
        )
    with pytest.raises(ValidationError):
        StructuredReadiness.model_validate(
            {**report, "session_worktrees": {"at": "x", "bots": {"b" * 101: {"count": 1, "bytes": 1}}}}
        )
    stored = {
        **report,
        "session_worktrees": {
            "at": "x",
            "bots": {qa: {"count": 1, "bytes": 2**64 - 1}, "ghost": {"count": 40, "bytes": gb}},
        },
    }
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runner_states SET readiness=? WHERE runner_id=?", (json.dumps(stored), runner))
    body, checks = health_of(api)
    assert [row["bot"] for row in body["computers"][0]["disk"]["session_worktrees"]] == ["ghost"]
    assert "session_worktrees:" + runner + ":ghost" in checks

    # Under both marks: shown on the disk row, no warning.
    small = {**report, "disk": {"total_bytes": 157 * gb, "free_bytes": 100 * gb}}
    small["session_worktrees"] = {"at": sessions["at"], "bots": {qa: {"count": 30, "bytes": 30 * gb}}}
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runner_states SET readiness=? WHERE runner_id=?", (json.dumps(small), runner))
    body, checks = health_of(api)
    assert body["computers"][0]["disk"]["session_worktrees"][0]["count"] == 30
    assert not [key for key in checks if key.startswith("session_worktrees:")]


def test_a_local_credential_key_that_is_not_backed_up_is_a_warning_or_a_note():
    from types import SimpleNamespace

    from backend import health

    remote = {"mode": "remote", "last_replicated_at": H.now(), "target_kind": "s3"}
    server, local = SimpleNamespace(loopback=False), SimpleNamespace(loopback=True)
    check = lambda backup, where=server: health._backups({"backup": backup}, where)
    # No local key (a KMS install, or no credential saved yet): as before.
    assert check({**remote, "credential_key": {"present": False}})["status"] == "ok"
    assert check(remote)["status"] == "ok"
    # Backups are set up and the key is not in them: a warning that says why.
    missing = check({**remote, "credential_key": {"present": True, "copied_at": None, "current": False}})
    assert missing["status"] == "warn" and "credential key" in missing["summary"] and missing["fixes"]
    assert (
        check({**remote, "credential_key": {"present": True, "copied_at": "2026-01-01T00:00:00Z", "current": True}})[
            "status"
        ]
        == "ok"
    )
    # No off-disk backup: the key is named in the note, and a quick start stays a note once it is copied.
    only = {"mode": "local-only", "last_replicated_at": None, "target_kind": "local"}
    held = {"present": True, "copied_at": "2026-01-01T00:00:00Z", "current": True}
    assert "credential key" in check({**only, "credential_key": held})["summary"]
    quiet = check({**only, "credential_key": held}, local)
    assert (
        quiet["status"] == "info"
        and "credential key" in quiet["summary"]
        and quiet["fixes"][0]["href"].endswith("#backups-and-restore")
    )
    assert check({**only, "credential_key": {**held, "copied_at": None, "current": False}}, local)["status"] == "warn"
    assert "credential key" in check({"mode": "off", "credential_key": held})["summary"]
    # github-app.key and slack.key, when present, must be in the backup as they are now too.
    files = {"github-app.key": {"present": True, "copied_at": None, "current": False}}
    behind = check({**remote, "credential_key": held, "key_files": files})
    assert behind["status"] == "warn" and "github-app.key" in behind["summary"]
    assert check({**only, "credential_key": held, "key_files": files}, local)["status"] == "warn"
    files["github-app.key"].update(copied_at="2026-01-01T00:00:00Z", current=True)
    assert check({**remote, "credential_key": held, "key_files": files})["status"] == "ok"


def test_secrets_a_missing_key_file_cannot_open_are_named_with_the_fix(environment):
    api = environment()
    state = api.app.state
    settings, store, github = state.store.settings, state.store, state.github_app
    with store.transaction() as c:
        github.save(
            c,
            "human:ana",
            "Acme",
            True,
            {
                "id": 7,
                "slug": "acme-tico",
                "client_id": "Iv1.synthetic",
                "pem": "synthetic-pem",
                "webhook_secret": "whsec-synthetic",
            },
        )
        state.directory.put_credentials(c, "human:ana", "entra", {"client_secret": "s"}, "app c in t")
    assert "sealed_secrets" not in health_of(api)[1]
    data = settings.db_path.parent
    (data / "github-app.key").rename(data / "github-app.key.elsewhere")
    check = health_of(api)[1]["sealed_secrets"]
    assert check["status"] == "warn" and check["fixes"]
    for words in (
        "GitHub App",
        "directory sync",
        "github-app.key is missing",
        "credential-key/github-app.key",
    ):
        assert words in check["summary"]
    assert not (data / "github-app.key").exists()  # Health and the reads behind it make no new key
    (data / "github-app.key.elsewhere").replace(data / "github-app.key")
    assert "sealed_secrets" not in health_of(api)[1]


def test_a_bot_its_computer_cannot_start_is_stuck_with_the_reason_and_one_fix(environment):
    """Queued work behind "Claude login required" is named at once (not after 15 minutes), with a sign-in fix
    for administrators; someone without Read access on the bot hears nothing about it."""
    import json

    api = environment()
    runner = enrolled(api)
    add_bot(api, "release")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET label='Team box' WHERE id=?", (runner,))
        c.execute(
            "UPDATE runner_states SET last_seen_at=?, readiness=? WHERE runner_id=?",
            (
                H.now(),
                json.dumps(
                    {
                        "schema_version": 1,
                        "runtimes": {
                            "claude": {"installed": True, "authenticated": "missing", "detail": "Claude login required"}
                        },
                        "bots": {
                            "release": {"ready": False, "runtime": "claude", "problems": ["Claude login required"]}
                        },
                    }
                ),
                runner,
            ),
        )
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('release',?,1,?,'t')",
            (runner, H.now()),
        )
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('release','ana')")
        BS.write(c, "release", {"runtime": "claude"})
        owner = "human:" + c.execute("SELECT id FROM humans ORDER BY id LIMIT 1").fetchone()[0]
        conversation = H.open_conversation(c, owner, [owner, "bot:release"], kind="chat")
        H._write_message(c, owner, "bot:release", "ship it", conversation, "say", {}, None, None)
    body, checks = health_of(api)
    assert checks["queue"]["status"] == "bad"
    assert "release" in checks["queue"]["summary"] and checks["queue"]["fixes"]
    [issue] = [
        i for i in api.get("/api/v2/health/issues", headers=signed_in()).json()["issues"] if i["kind"] == "queue"
    ]
    assert issue["bot"] == "release" and issue["queued"] == 1 and issue["oldest_minutes"] == 0
    assert issue["reason"] == "not_ready" and "Claude login required" in issue["text"] and issue["fixes"]
    [row] = body["stuck"]
    assert row["bot"] == "release" and row["why"] == "Claude login required on Team box"
    assert row["fix"]["login"] == {"runner_id": runner, "runtime": "claude", "computer": "Team box"}
    # The model picker gets the same answer from the same rule (backend/readiness.py can_run).
    picker = api.get("/api/v2/operations", headers=signed_in()).json()["runnable"]["release"]["claude"]
    assert picker["can_run"] is False and picker["short"] == "sign in" and picker["sign_in"]["runner_id"] == runner
    assert health_of(api, as_person(api, "quinn"))[0]["stuck"][0]["fix"] is None  # readable: the reason, no fix
    from backend import bot_access as A

    only_ana = A.audience({"people": ["ana"]})
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE bot_config SET access=? WHERE bot='release'",
            (A.stored({"see": only_ana, "read": only_ana, "write": only_ana}),),
        )
    body, checks = health_of(api, as_person(api, "quinn"))
    assert body["stuck"] == [] and "release" not in json.dumps(body)


def test_a_chat_waiting_on_its_own_model_sign_in_says_so_and_other_waits_keep_their_reason(environment):
    """The queued chat names a sign-in reason (the Set up chat shows a Sign in hint from it) only when this bot's own
    model is not signed in on its own computer. A bot on another runtime that waits on something else keeps its reason,
    even while the team's default model is signed in nowhere."""
    import json

    api = environment()
    revision = api.get("/api/v2/providers", headers=signed_in()).json()["revision"]
    assert (
        api.put(
            "/api/v2/providers",
            headers=signed_in(),
            json={"enabled": ["openai", "anthropic"], "runtime": "claude", "expected_revision": revision},
        ).status_code
        == 200
    )
    runner = enrolled(api)
    add_bot(api, "writer")
    add_bot(api, "coder")

    def report(claude):
        with api.app.state.store.transaction() as c:
            c.execute(
                "UPDATE runner_states SET last_seen_at=?, readiness=? WHERE runner_id=?",
                (
                    H.now(),
                    json.dumps(
                        {
                            "schema_version": 1,
                            "runtimes": {
                                "claude": {
                                    "installed": True,
                                    "authenticated": claude,
                                    "detail": "" if claude == "ready" else "Claude login required",
                                },
                                "codex": {"installed": True, "authenticated": "ready"},
                            },
                            "bots": {
                                "writer": {
                                    "ready": claude == "ready",
                                    "runtime": "claude",
                                    "problems": [] if claude == "ready" else ["Claude login required"],
                                },
                                "coder": {
                                    "ready": False,
                                    "runtime": "codex",
                                    "problems": ["Missing bot repository or AGENTS.md"],
                                },
                            },
                        }
                    ),
                    runner,
                ),
            )

    report("missing")
    chats = {}
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('coder','ana')")
        BS.write(c, 'coder', {'runtime': 'codex'})
        owner = "human:" + c.execute("SELECT id FROM humans ORDER BY id LIMIT 1").fetchone()[0]
        for bot in ("writer", "coder"):
            c.execute(
                "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'t')",
                (bot, runner, H.now()),
            )
            chats[bot] = H.open_conversation(c, owner, [owner, "bot:" + bot], kind="chat")
            H._write_message(c, owner, "bot:" + bot, "start setup", chats[bot], "say", {}, None, None)
    snapshot = lambda bot: api.get(
        "/api/v2/conversations/" + chats[bot]["id"] + "/snapshot", headers=signed_in()
    ).json()["execution"]
    writer, coder = snapshot("writer"), snapshot("coder")
    assert writer["state"] == "queued" and writer["readiness_reason"] == "model_sign_in"
    assert writer["label"] == "Saved — Claude login required"
    assert "readiness_reason" not in coder and coder["label"] == "Saved — Missing bot repository or AGENTS.md"
    assert health_of(api)[1]["models"]["summary"] == "No online computer is signed in to your model."
    report("ready")
    assert "readiness_reason" not in snapshot("writer") and health_of(api)[1]["models"]["status"] == "ok"


def test_an_antigravity_bot_is_not_told_to_sign_in_to_gemini_cli(environment):
    """The sign-in hint and Health's stuck check judge the bot's own runtime: an Antigravity bot of a company on Google,
    on a computer whose older runner still reports the retired Gemini CLI signed out, keeps its own reason and gets no
    Gemini sign-in fix."""
    import json

    api = environment()
    revision = api.get("/api/v2/providers", headers=signed_in()).json()["revision"]
    assert (
        api.put(
            "/api/v2/providers",
            headers=signed_in(),
            json={"enabled": ["google"], "runtime": "antigravity", "expected_revision": revision},
        ).status_code
        == 200
    )
    runner = enrolled(api)
    add_bot(api, "scout")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET label='Team box' WHERE id=?", (runner,))
        c.execute(
            "UPDATE runner_states SET last_seen_at=?, readiness=? WHERE runner_id=?",
            (
                H.now(),
                json.dumps(
                    {
                        "schema_version": 1,
                        "runtimes": {
                            "gemini": {
                                "installed": True,
                                "authenticated": "missing",
                                "detail": "Gemini login required",
                            },
                            "antigravity": {"installed": True, "authenticated": "ready"},
                        },
                        "bots": {
                            "scout": {
                                "ready": False,
                                "runtime": "antigravity",
                                "problems": ["Missing bot repository or AGENTS.md"],
                            }
                        },
                    }
                ),
                runner,
            ),
        )
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('scout','ana')")
        BS.write(c, 'scout', {"runtime": "antigravity", "harness": "antigravity"})
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('scout',?,1,?,'t')",
            (runner, H.now()),
        )
        owner = "human:" + c.execute("SELECT id FROM humans ORDER BY id LIMIT 1").fetchone()[0]
        chat = H.open_conversation(c, owner, [owner, "bot:scout"], kind="chat")
        H._write_message(c, owner, "bot:scout", "start setup", chat, "say", {}, None, None)
    execution = api.get("/api/v2/conversations/" + chat["id"] + "/snapshot", headers=signed_in()).json()["execution"]
    assert execution["state"] == "queued" and "readiness_reason" not in execution
    assert execution["label"] == "Saved — Missing bot repository or AGENTS.md"
    [row] = health_of(api)[0]["stuck"]
    assert row["bot"] == "scout" and row["why"] == "Missing bot repository or AGENTS.md on Team box"
    assert "Gemini" not in json.dumps(row) and "login" not in row["fix"] and "move" not in row["fix"]
    from backend.readiness import can_run

    with api.app.state.store.transaction() as c:
        assert "sign_in" not in can_run(c, "scout", "antigravity")


def test_computer_sign_in_names_only_a_model_its_bots_run_on(environment):
    """The company default is Codex but the bots here run on Claude: no Codex warning, still a Sign in button."""
    import json

    api = environment()
    revision = api.get("/api/v2/providers", headers=signed_in()).json()["revision"]
    assert (
        api.put(
            "/api/v2/providers",
            headers=signed_in(),
            json={"enabled": ["openai", "anthropic"], "runtime": "codex", "expected_revision": revision},
        ).status_code
        == 200
    )
    runner = enrolled(api)
    add_bot(api, "writer")
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('writer','ana')")
        BS.write(c, 'writer', {'runtime': 'claude'})
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('writer',?,1,?,'t')",
            (runner, H.now()),
        )
    heartbeat(
        api,
        runner,
        runtimes={
            "codex": {"installed": True, "authenticated": "missing"},
            "claude": {"installed": True, "authenticated": "ready"},
        },
    )
    body, checks = health_of(api)
    assert "computer_signin" not in checks
    assert next(r for r in body["computers"][0]["runtimes"] if r["name"] == "codex")["signable"]
    add_bot(api, "coder")
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('coder','ana')")
        BS.write(c, 'coder', {'runtime': 'codex'})
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('coder',?,1,?,'t')",
            (runner, H.now()),
        )
    _, checks = health_of(api)
    signin = checks["computer_signin"]
    assert "sign in to Codex" in signin["summary"]
    assert [fix["href"] for fix in signin["fixes"]] == ["#/bot/coder/computer", "#/settings/providers"]
    assert [fix["href"] for fix in checks["computer_logins"]["fixes"]] == ["#/bot/coder/computer"]


def test_a_computer_with_no_bots_and_no_company_default_is_asked_to_sign_in_on_the_one_cli_it_installs(environment):
    """No default model: the computer installs only providers.default_runtime (Claude before Codex), so that is the
    one it is asked to sign in on and the one it needs; Codex, installed anyway, is only signable."""
    from backend.store import encode

    api = environment()
    with api.app.state.store.transaction() as c:  # a stored record with no default model
        c.execute("DELETE FROM registry_metadata WHERE key='providers'")
        c.execute(
            "INSERT INTO registry_metadata VALUES('providers',?)",
            (encode({"revision": 1, "enabled": ["openai", "anthropic"], "runtime": "", "model": ""}),),
        )
    runner = enrolled(api)
    heartbeat(
        api,
        runner,
        runtimes={
            "codex": {"installed": True, "authenticated": "missing"},
            "claude": {"installed": True, "authenticated": "missing"},
        },
    )
    body, checks = health_of(api)
    runtimes = {r["name"]: r for r in body["computers"][0]["runtimes"]}
    assert runtimes["claude"]["sign_in"] and runtimes["claude"]["needed"]
    assert not runtimes["codex"]["sign_in"] and not runtimes["codex"]["needed"] and runtimes["codex"]["signable"]
    assert "sign in to Claude Code" in checks["computer_signin"]["summary"]
    assert "Codex" not in checks["computer_signin"]["summary"]
    assert checks["computer_signin"]["fixes"][0]["href"] == f"#/computers/{runner}"


def _claude_signed_out_on_an_isolated_computer(api, runner, *, isolated):
    """Claude Code installed and not signed in on `runner`, Pi installed, and one active claude bot there (`writer`)."""
    readiness = {
        "schema_version": 1,
        "isolated": isolated,
        "runtimes": {
            "claude": {"installed": True, "authenticated": "missing", "detail": "Claude login required"},
            "pi": {"installed": True, "authenticated": "missing"},
        },
        "bots": {
            "writer": {
                "ready": False,
                "runtime": "claude",
                "model": "claude-opus-5-5",
                "repository_present": True,
                "configuration_valid": True,
                "problems": ["Claude login required"],
                "sign_in": "missing",
            }
        },
    }
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=?, readiness=? WHERE runner_id=?",
            (H.now(), json.dumps(readiness), runner),
        )


def test_a_bot_the_gateway_runs_while_claude_code_is_signed_out_is_not_an_alarm(environment, monkeypatch):
    """Under the recommended choice with the Tico AI Gateway connected, a claude bot whose Claude Code is not signed in
    on an isolated computer runs its turns on the Gateway (models_preset.waiting): Models says so instead of "No online
    computer is signed in", the computer's Claude login is not an unavailable login, and no sign-in alarm is raised.
    Under the subscriptions choice, with the Gateway off, or on a computer that does not run bots as their own user,
    the same computer keeps its three alarms."""
    api = environment()
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake, token=TOKEN)

    def choose(preset):
        revision = api.get("/api/v2/providers", headers=signed_in()).json()["revision"]
        body = {
            "enabled": ["openai", "anthropic"],
            "runtime": "claude",
            "model": "claude-opus-5-5",
            "preset": preset,
            "expected_revision": revision,
        }
        assert api.put("/api/v2/providers", headers=signed_in(), json=body).status_code == 200

    def alarms():
        checks = health_of(api)[1]
        return checks["models"], checks.get("computer_logins"), checks.get("computer_signin")

    choose(models_preset.RECOMMENDED)
    runner = enrolled(api)
    add_bot(api, "writer")
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('writer','ana')")
        BS.write(c, "writer", {"runtime": "claude", "model": "claude-opus-5-5"})
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('writer',?,1,?,'t')",
            (runner, H.now()),
        )
    _claude_signed_out_on_an_isolated_computer(api, runner, isolated=True)
    models, logins, signin = alarms()
    assert (
        models["status"] == "ok" and models["summary"] == "Bots run on Tico AI Gateway until Claude Code is signed in."
    )
    assert logins is None and signin is None

    # The same computer, the same bot: the choice or the computer (or the Gateway) decides, not the bot.
    def keeps_its_alarms():
        models, logins, signin = alarms()
        assert models["status"] == "bad" and models["summary"] == "No online computer is signed in to your model."
        assert logins["status"] == "bad" and "Claude Code" in logins["summary"]
        assert signin["status"] == "warn" and "sign in to Claude Code" in signin["summary"]

    choose("subscriptions")
    keeps_its_alarms()
    choose(models_preset.RECOMMENDED)
    _claude_signed_out_on_an_isolated_computer(api, runner, isolated=False)
    keeps_its_alarms()
    _claude_signed_out_on_an_isolated_computer(api, runner, isolated=True)
    assert alarms()[0]["status"] == "ok"
    delete(api, "providers/gateway", token=TOKEN)
    keeps_its_alarms()


def test_queued_work_the_gateway_runs_is_not_held_behind_a_sign_in(environment, monkeypatch):
    """A claude bot whose only readiness problem is a Claude Code sign-in the Tico AI Gateway covers
    (models_preset.waiting, the claim's own rule) is not "Claude login required": its young queue is no alarm, and an
    old one is named with the claim's own reason. Under the subscriptions choice the same queue is "Claude login
    required" at once, as before."""
    api = environment()
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake, token=TOKEN)

    def choose(preset):
        revision = api.get("/api/v2/providers", headers=signed_in()).json()["revision"]
        body = {
            "enabled": ["openai", "anthropic"],
            "runtime": "claude",
            "model": "claude-opus-5-5",
            "preset": preset,
            "expected_revision": revision,
        }
        assert api.put("/api/v2/providers", headers=signed_in(), json=body).status_code == 200

    choose(models_preset.RECOMMENDED)
    runner = enrolled(api)
    add_bot(api, "writer")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET label='Team box' WHERE id=?", (runner,))
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('writer','ana')")
        BS.write(c, "writer", {"runtime": "claude", "model": "claude-opus-5-5"})
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('writer',?,1,?,'t')",
            (runner, H.now()),
        )
        owner = "human:" + c.execute("SELECT id FROM humans ORDER BY id LIMIT 1").fetchone()[0]
        conversation = H.open_conversation(c, owner, [owner, "bot:writer"], kind="chat")
        H._write_message(c, owner, "bot:writer", "ship it", conversation, "say", {}, None, None)
    _claude_signed_out_on_an_isolated_computer(api, runner, isolated=True)

    body, checks = health_of(api)
    assert body["stuck"] == [] and checks["queue"]["status"] != "bad"
    assert "login required" not in json.dumps(checks["queue"])

    # An old queue is still named, with the claim's reason rather than the sign-in.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET created_at=? WHERE bot_id='writer'", (H.shift(H.now(), minutes=-240),))
    body, checks = health_of(api)
    assert "login required" not in json.dumps(checks["queue"]).lower()
    [row] = body["stuck"]  # the claim holds nothing here, so the runner not taking it is the problem
    assert row["reason"] == "slow" and row["why"] == "Not started after 15 min"
    assert row["queue_reasons"] == [{"reason": "slow", "queued": 1, "oldest": row["oldest"]}]

    # Not covered by the Gateway: the sign-in holds the work, as before.
    choose("subscriptions")
    body, checks = health_of(api)
    [row] = body["stuck"]
    assert row["bot"] == "writer" and row["why"] == "Claude login required on Team box"


def test_models_check_recognises_agent_subscriptions(environment):
    """When every active bot on a wanted runtime has an agent_subscription backed by a working
    model_subscription, the models check is "ok" even though the computer has no local login.
    When the subscription needs reconnection the check is "bad" with a subscription-specific message.
    Without any subscription the existing "No online computer is signed in" message stays."""
    api = environment()
    revision = api.get("/api/v2/providers", headers=signed_in()).json()["revision"]
    assert (
        api.put(
            "/api/v2/providers",
            headers=signed_in(),
            json={
                "enabled": ["anthropic"],
                "runtime": "claude",
                "model": "claude-opus-5-5",
                "preset": "subscriptions",
                "expected_revision": revision,
            },
        ).status_code
        == 200
    )
    runner = enrolled(api)
    add_bot(api, "writer")
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('writer','ana')")
        BS.write(c, "writer", {"runtime": "claude", "model": "claude-opus-5-5"})
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('writer',?,1,?,'t')",
            (runner, H.now()),
        )
    heartbeat(
        api,
        runner,
        seconds_ago=5,
        runtimes={"claude": {"installed": True, "authenticated": "missing"}},
    )

    # No subscription at all: the existing blocker stays.
    checks = health_of(api)[1]
    assert checks["models"]["status"] == "bad"
    assert checks["models"]["summary"] == "No online computer is signed in to your model."

    # Add a working model_subscription and assign it to the bot via agent_subscriptions.
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO model_subscriptions(id,kind,name,sealed,status,added_by,created_at,updated_at,owner_id) "
            "VALUES('sub1','claude_token','Company Max','sealed-token','working','human:ana',?,?,'human:ana')",
            (H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO agent_subscriptions(bot,runtime,kind,subscription_id,set_by,updated_at) "
            "VALUES('writer','claude','plan','sub1','human:ana',?)",
            (H.now(),),
        )

    checks = health_of(api)[1]
    assert checks["models"]["status"] == "ok"
    assert checks["models"]["summary"] == "Claude Code runs on your AI subscriptions."

    # Break the subscription: status becomes needs_reconnect.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id='sub1'")

    checks = health_of(api)[1]
    assert checks["models"]["status"] == "bad"
    assert "subscription needs to be reconnected" in checks["models"]["summary"]

    # Restore the subscription.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET status='working' WHERE id='sub1'")

    checks = health_of(api)[1]
    assert checks["models"]["status"] == "ok"


def test_subscription_pool_cross_runtime_isolation(environment):
    """A working codex_login pool subscription must NOT make _has_working_subscription return True for
    runtime="claude" — the pool branch must filter subscription kinds to those whose runtime matches."""
    api = environment()
    revision = api.get("/api/v2/providers", headers=signed_in()).json()["revision"]
    assert (
        api.put(
            "/api/v2/providers",
            headers=signed_in(),
            json={
                "enabled": ["anthropic"],
                "runtime": "claude",
                "model": "claude-opus-5-5",
                "preset": "subscriptions",
                "expected_revision": revision,
            },
        ).status_code
        == 200
    )
    runner = enrolled(api)
    add_bot(api, "writer")
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('writer','ana')")
        BS.write(c, "writer", {"runtime": "claude", "model": "claude-opus-5-5"})
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('writer',?,1,?,'t')",
            (runner, H.now()),
        )
    heartbeat(
        api,
        runner,
        seconds_ago=5,
        runtimes={"claude": {"installed": True, "authenticated": "missing"}},
    )

    # Pool subscription for codex (working) + broken claude subscription, assigned as pool to the bot.
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO model_subscriptions(id,kind,name,sealed,status,added_by,created_at,updated_at,owner_id) "
            "VALUES('codex-sub','codex_login','Codex Plan','sealed-token','working','human:ana',?,?,'human:ana')",
            (H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO model_subscriptions(id,kind,name,sealed,status,added_by,created_at,updated_at,owner_id) "
            "VALUES('claude-sub','claude_token','Claude Plan','sealed-token','needs_reconnect','human:ana',?,?,'human:ana')",
            (H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO agent_subscriptions(bot,runtime,kind,person,set_by,updated_at) "
            "VALUES('writer','claude','pool','human:ana','human:ana',?)",
            (H.now(),),
        )

    # The working codex_login must not satisfy the claude runtime check.
    checks = health_of(api)[1]
    assert checks["models"]["status"] == "bad"
    assert "subscription needs to be reconnected" in checks["models"]["summary"]


def test_archived_bot_subscription_does_not_affect_models_check(environment):
    """An archived bot's agent_subscription row must not cause the models check to show subscription
    messages when no active bot uses that subscription."""
    api = environment()
    revision = api.get("/api/v2/providers", headers=signed_in()).json()["revision"]
    assert (
        api.put(
            "/api/v2/providers",
            headers=signed_in(),
            json={
                "enabled": ["anthropic"],
                "runtime": "claude",
                "model": "claude-opus-5-5",
                "preset": "subscriptions",
                "expected_revision": revision,
            },
        ).status_code
        == 200
    )
    runner = enrolled(api)
    add_bot(api, "writer")
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('writer','ana')")
        BS.write(c, "writer", {"runtime": "claude", "model": "claude-opus-5-5"})
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('writer',?,1,?,'t')",
            (runner, H.now()),
        )
        # Archive the bot.
        c.execute("UPDATE bots SET state='archived' WHERE id='writer'")
    heartbeat(
        api,
        runner,
        seconds_ago=5,
        runtimes={"claude": {"installed": True, "authenticated": "missing"}},
    )

    # The archived bot has an agent_subscription with a working model_subscription.
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO model_subscriptions(id,kind,name,sealed,status,added_by,created_at,updated_at,owner_id) "
            "VALUES('sub1','claude_token','Company Max','sealed-token','working','human:ana',?,?,'human:ana')",
            (H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO agent_subscriptions(bot,runtime,kind,subscription_id,set_by,updated_at) "
            "VALUES('writer','claude','plan','sub1','human:ana',?)",
            (H.now(),),
        )

    # The archived bot's subscription should not make the models check show subscription messages.
    checks = health_of(api)[1]
    assert checks["models"]["status"] == "bad"
    assert checks["models"]["summary"] == "No online computer is signed in to your model."


def test_a_bot_over_the_daily_token_threshold_is_flagged(environment):
    """Uncached input only: cache reads are cheap and would dominate the count."""
    api = environment()
    add_bot(api, "loop")
    api.app.state.store.settings.token_alert_input = 1000
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO attempts(id,bot_id,created_at) VALUES('t1','loop',?)", (H.now(),))
        c.execute("INSERT INTO attempts(id,bot_id,created_at) VALUES('t0','loop',?)", (H.shift(H.now(), hours=-30),))
        segment(c, "t1", input_tokens=1100, cached_tokens=90000)
        segment(c, "t0", input_tokens=9000)
    checks = health_of(api)[1]
    assert checks["tokens"]["status"] == "warn" and "1,100 uncached input tokens in 24 h" in checks["tokens"]["summary"]


def _parked(api, slug, days_ago, created_by="", operator="morgan"):
    add_bot(api, slug)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO bot_config(bot,owner_id,onboarding_state,created_by) VALUES(?,?,'needs_setup',?) ON CONFLICT(bot) DO UPDATE SET onboarding_state='needs_setup', owner_id=excluded.owner_id, created_by=excluded.created_by",
            (slug, operator, created_by),
        )
        BS.write(c, slug, {})
        c.execute("UPDATE bots SET created_at=? WHERE slug=?", (H.shift(H.now(), days=-days_ago), slug))


def test_a_bot_left_in_setup_warns_once_its_held_work_is_old_is_stuck_for_a_day_and_is_nudged_once(environment):
    """One install: held work an hour old warns (a parked bot holds work on purpose, so it is not "slow"); a bot parked
    over a day is on Health's stuck list and only someone who may manage it gets the finish; and a bot left in setup
    is nudged once to whoever its setup reminder goes to, and to nobody while that reminder is open."""
    from backend import setup_stuck

    api = environment()
    add_bot(api, "held")
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, H.TICO_ACTOR, "Ticket 42", "", "bot:held")  # from before an upgrade
        c.execute(
            "INSERT INTO bot_config(bot,owner_id,onboarding_state) VALUES('held','ana','needs_setup') ON CONFLICT(bot) DO UPDATE SET onboarding_state='needs_setup'"
        )
        BS.write(c, 'held', {})
    assert "setup:held" not in health_of(api)[1]  # just filed: setup may be under way
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET created_at='2026-01-02T03:04:05Z' WHERE id=?", (task["id"],))
    check = health_of(api)[1]["setup:held"]
    assert (
        check["status"] == "warn" and check["summary"] == "held is still onboarding; 1 task waiting since 2026-01-02."
    )
    assert check["label"] == "Onboarding not finished"
    assert check["fixes"][0]["href"] == "#/bot/held"
    assert "setup:held" not in health_of(api, as_person(api, "quinn"))[1]
    with api.app.state.store.transaction() as c:  # finished, so it is out of the lists below
        c.execute("UPDATE bot_config SET onboarding_state='onboarded' WHERE bot='held'")
        c.execute("DELETE FROM jobs WHERE bot_id='held'")

    _parked(api, "support", 14)
    _parked(api, "sales", 0)  # added today: setup may be under way
    stuck = {row["bot"]: row for row in health_of(api)[0]["stuck"]}
    assert set(stuck) == {"support"} and stuck["support"]["reason"] == "setup"
    assert stuck["support"]["why"] == "Stuck in onboarding for 14 days"
    assert stuck["support"]["fix"]["finish"] == {"bot": "support"}
    quinn = as_person(api, "quinn")  # neither an owner of it nor an administrator
    assert all(row["fix"] is None for row in health_of(api, quinn)[0]["stuck"])
    assert api.post("/api/v2/bots/support/onboarded", json={}, headers=quinn).status_code == 403
    assert (
        api.post("/api/v2/bots/support/onboarded", json={}, headers=signed_in()).json()["onboarding_state"]
        == "onboarded"
    )
    assert health_of(api)[0]["stuck"] == []

    _parked(api, "tess", 3, created_by="human:quinn")
    _parked(api, "rob", 3, operator="quinn")  # nobody known added it: its operator, as the reminder picks
    _parked(api, "ops", 3, created_by="human:quinn")
    with api.app.state.store.transaction() as c:
        # An install from before the reminders were retired still holds ops's open "Finish onboarding" task: it has its ask.
        reminder = H.task_create(
            c, H.TICO_ACTOR, "Finish onboarding ops", "Still onboarding.", "human:quinn", deduplicate=False, lint=False
        )
        H.event(c, H.TICO_ACTOR, "bot.setup_reminder", "ops", {"task": reminder["id"], "owner": "human:quinn"})
        assert H._open_setup_reminder(c, "ops")["owner_id"] == "human:quinn"
        told = setup_stuck.nudge(c)
        assert told == {"tess": ["human:quinn"], "rob": ["human:quinn"]}
        assert setup_stuck.nudge(c) == {}
        notes = c.execute(
            "SELECT recipient_id,body FROM messages WHERE sender_id='keeper' AND body LIKE '%waiting in setup%'"
        )
        assert sorted(r["recipient_id"] for r in notes) == ["human:quinn", "human:quinn"]


def test_a_repository_a_computer_could_not_copy_is_named_with_gits_reason(request):
    from backend.repositories import save_metadata

    api = request.getfixturevalue("environment")()
    runner = enrolled(api)
    heartbeat(api, runner, seconds_ago=5, runtimes=SIGNED_IN)
    why = (
        "Cloning the local mirror of acme/web failed: error: unable to create file a: Filename too long. "
        "Retrying in 5 minutes, or restart the computer's runner to retry now"
    )
    with api.app.state.store.transaction() as c:
        save_metadata(
            c,
            "computer-repositories:" + runner,
            {
                "repositories": [
                    {"full_name": "acme/web", "state": "failed", "last_fetch": None, "size_mb": 0, "error": why},
                    {"full_name": "acme/api", "state": "cloned", "last_fetch": None, "size_mb": 1},
                ]
            },
        )
    check = health_of(api)[1]["repository_copies"]
    assert check["status"] == "warn"
    assert "acme/web on " in check["summary"] and "Filename too long" in check["summary"]
    assert "acme/api" not in check["summary"]
    heartbeat(api, runner, seconds_ago=3600, runtimes=SIGNED_IN)  # an offline computer is reported elsewhere
    assert "repository_copies" not in health_of(api)[1]


def _hosted(api, runner, bot, report):
    import json

    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET label='Team box' WHERE id=?", (runner,))
        c.execute(
            "UPDATE runner_states SET last_seen_at=?, readiness=? WHERE runner_id=?",
            (H.now(), json.dumps({"schema_version": 1, "runtimes": SIGNED_IN, "bots": {bot: report}}), runner),
        )
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'t') "
            "ON CONFLICT(bot) DO NOTHING",
            (bot, runner, H.now()),
        )


def test_a_harness_deny_on_a_github_write_the_access_allows_is_named(environment):
    """A bot that may push but whose Claude Code settings deny `git push` stops at that step; a bot that only reads
    keeps its denies, and the deny on its own repository is not counted. Its `gh` denies are not named here: write
    access does not say its work opens pull requests or issues (its AGENTS.md does: "Claude Code permissions")."""
    api = environment()
    runner = enrolled(api)
    add_bot(api, "monitor")
    deny = "Claude Code settings deny: gh issue, gh pr create, git push"
    tool = {
        "service": "github",
        "identity": "acme/app",
        "can": ["read", "write", "pull_requests"],
        "scope": {"repo": "acme/app"},
    }
    _hosted(api, runner, "monitor", {"ready": True, "runtime": "claude", "warnings": [deny], "tools": [tool]})
    check = health_of(api)[1]["harness_denies"]
    assert check["status"] == "warn" and check["label"] == "Harness permissions"
    assert "monitor may write to acme/app" in check["summary"]
    assert "deny git push." in check["summary"] and "gh " not in check["summary"]
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO humans(id,name,email) VALUES('sam','Sam','sam@example.com')")
    assert "harness_denies" not in health_of(api, as_person(api, "sam"))[1]
    _hosted(
        api,
        runner,
        "monitor",
        {"ready": True, "runtime": "claude", "warnings": [deny], "tools": [dict(tool, can=["read"])]},
    )
    assert "harness_denies" not in health_of(api)[1]
    _hosted(
        api,
        runner,
        "monitor",
        {
            "ready": True,
            "runtime": "claude",
            "warnings": [deny],
            "tools": [dict(tool, identity="bot-monitor", scope={"repo": "bot-monitor"})],
        },
    )
    assert "harness_denies" not in health_of(api)[1]
    # Denying `gh` writes to a bot that may push is its owner's policy, not a leftover: write access says nothing about
    # whether its work opens, comments on or merges pull requests.
    _hosted(
        api,
        runner,
        "monitor",
        {
            "ready": True,
            "runtime": "claude",
            "tools": [tool],
            "warnings": [
                "Claude Code settings deny: gh pr comment, gh pr create, gh pr edit, gh pr merge, gh pr review"
            ],
        },
    )
    assert "harness_denies" not in health_of(api)[1]


def test_a_read_only_reviewer_given_every_repository_keeps_its_denies(environment, monkeypatch):
    """Every repository comes with write by default; a bot whose bot.yaml reads GitHub only is not flagged for it,
    while a repository a person chose for it with write is."""
    api = environment()
    settings = api.app.state.store.settings
    monkeypatch.setattr(settings, "github_owner", "acme")
    runner = enrolled(api)
    add_bot(api, "reviewer")
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO repositories(full_name,enabled,bot_repo) VALUES('acme/product',1,0)")
        c.execute(
            "INSERT INTO bot_config(bot,repo,owner_id) VALUES('reviewer','bot-reviewer','ana') ON CONFLICT(bot) DO UPDATE SET repo=excluded.repo"
        )
        BS.write(c, 'reviewer', {'repo_access_mode': 'all'})
    read = {"service": "github", "identity": "acme/docs", "can": ["read"], "scope": {"repo": "acme/docs"}}
    deny = "Claude Code settings deny: gh pr comment, gh pr create, gh pr review, git push"
    _hosted(api, runner, "reviewer", {"ready": True, "runtime": "claude", "warnings": [deny], "tools": [read]})
    from backend.bot_tools import listing

    with api.app.state.store.read() as c:
        assert any(
            t["identity"] == "acme/product" and "write" in t["can"] for t in listing(c, settings, "reviewer")["tools"]
        )
    assert "harness_denies" not in health_of(api)[1]
    with api.app.state.store.transaction() as c:
        BS.write(c, 'reviewer', {'repo_access_mode': 'chosen'})
        c.execute("INSERT INTO bot_repo_access VALUES('reviewer','acme/product','write')")
    summary = health_of(api)[1]["harness_denies"]["summary"]
    assert "reviewer may write to acme/product" in summary and "deny git push." in summary


def test_harness_denies_answers_each_bot_as_a_bot_by_bot_pass_does(environment, monkeypatch):
    """The shared reads behind harness_denies give each bot the answer its own listing gives, for bots in each state."""
    from backend import bot_tools
    from backend.health import harness_denies

    api = environment()
    settings = api.app.state.store.settings
    monkeypatch.setattr(settings, "github_owner", "acme")
    runner = enrolled(api)
    deny = "Claude Code settings deny: gh pr create, git push"
    write = {
        "service": "github",
        "identity": "acme/app",
        "can": ["read", "write", "pull_requests"],
        "scope": {"repo": "acme/app"},
    }
    states = {  # bot: (its bot_config row's settings, or None for no row, its bot.yaml tools)
        "chosen": ('{"repo_access_mode": "chosen"}', [write]),
        "reader": ('{"repo_access_mode": "own"}', [dict(write, can=["read"])]),
        "owner": (
            '{"repo_access_mode": "own"}',
            [dict(write, identity="acme/bot-owner", scope={"repo": "acme/bot-owner"})],
        ),
        "everywhere": (
            '{"repo_access_mode": "all"}',
            [dict(write, identity="acme/other", scope={"repo": "acme/other"})],
        ),
        "unconfigured": (None, [write]),
    }
    readiness = {}
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO repositories(full_name,enabled,bot_repo) VALUES('acme/shared',1,0)")
    for slug, (config, tools) in states.items():
        add_bot(api, slug)
        readiness[slug] = {"ready": True, "runtime": "claude", "warnings": [deny], "tools": tools}
        with api.app.state.store.transaction() as c:
            if config:
                c.execute("INSERT INTO bot_config(bot,repo,owner_id) VALUES(?,?,'ana')", (slug, 'bot-' + slug))
                BS.write(c, slug, json.loads(config))
            c.execute(
                "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'t')",
                (slug, runner, H.now()),
            )
            if slug == "chosen":
                c.execute("INSERT INTO bot_repo_access VALUES('chosen','acme/app','write')")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET label='Team box' WHERE id=?", (runner,))
        c.execute(
            "UPDATE runner_states SET last_seen_at=?, readiness=? WHERE runner_id=?",
            (H.now(), json.dumps({"schema_version": 1, "runtimes": SIGNED_IN, "bots": readiness}), runner),
        )
    with api.app.state.store.read_transaction() as c:
        batched = harness_denies(c, settings)
        # The bot-by-bot pass: each bot's listing reads its own rows, with nothing primed and no shared reads.
        listing = bot_tools.listing
        monkeypatch.setattr(bot_tools, "prime_state", lambda c, bots: None)
        monkeypatch.setattr(bot_tools, "listing", lambda c, settings, bot, reads=None: listing(c, settings, bot))
        bot_by_bot = harness_denies(c, settings)
    assert batched == bot_by_bot
    assert {bot for bot, _, _ in batched} == {"chosen", "everywhere", "unconfigured"}

    # A failure in the shared read falls back to the bot-by-bot pass instead of ending the health response.
    def unreadable(c, bots):
        raise RuntimeError("unreadable")

    with api.app.state.store.read_transaction() as c:
        monkeypatch.setattr(bot_tools, "prime_state", unreadable)
        assert harness_denies(c, settings) == batched


def test_listening_health_names_a_source_whose_read_was_blocked(environment):
    from backend import automation_flow as F
    from backend import automations
    from backend import listening as L
    from backend.tests.helpers.listening import NOTE, SEARCH

    api = environment()
    assert "listening" not in health_of(api)[1]
    limits = [{"count": 5, "per": "day"}]
    trigger = {"type": "listening", "sources": [SEARCH], "rules": [], "limits": limits, "at": "08:00", "tz": "UTC"}

    def read(status, error=""):
        with api.app.state.store.transaction() as c:
            found = c.execute("SELECT id FROM listening_sources WHERE automation_id='auto_heard'").fetchone()
            L.save(c, L._source(c, found["id"]), status, [], error=error)

    with api.app.state.store.transaction() as c:
        flow = {"name": "Standups", "owner": "person:" + automations.top_person(c), "trigger": trigger, "steps": [NOTE]}
        automations._save(c, H.TICO_ACTOR, "auto_heard", F.check(flow), None)
    read("blocked", "Sign in again")
    check = health_of(api)[1]["listening"]
    assert check["status"] == "warn" and "Sign in again" in check["summary"]
    read("ok")
    assert "listening" not in health_of(api)[1]


def test_a_computer_on_the_python_runner_is_told_to_update_and_the_heartbeat_takes_the_engine(environment):
    import json
    from backend.models import StructuredReadiness

    report = StructuredReadiness.model_validate({"engine": {"name": "python", "note": "TICO_RUNNER_ENGINE=python"}})
    assert report.model_dump()["engine"] == {"name": "python", "build": "", "note": "TICO_RUNNER_ENGINE=python"}
    assert "engine" not in StructuredReadiness.model_validate({}).model_dump()
    api = environment()
    runner = enrolled(api)
    for engine, warned in (
        ({"name": "rust", "build": "0123456789abcdef"}, False),
        ({"name": "python", "note": "TICO_RUNNER_ENGINE=python"}, True),
    ):
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE runners SET label='Team box' WHERE id=?", (runner,))
            c.execute(
                "UPDATE runner_states SET last_seen_at=?, readiness=? WHERE runner_id=?",
                (H.now(), json.dumps({"schema_version": 1, "runtimes": {}, "bots": {}, "engine": engine}), runner),
            )
        check = health_of(api)[1].get("engine:" + runner)
        assert bool(check) == warned
    assert check["status"] == "warn" and check["summary"] == (
        "Team box runs the Python runner, which Tico no longer ships. Update this computer."
    )


def claimable(c, runner, *bots):
    """`bots` as a claim on `runner` could take their work: configured, and ready there. Anything less is a reason the
    claim holds the work (execution.claim_refusal), which Health names instead of "slow"."""
    import json

    for bot in bots:
        if c.execute("INSERT OR IGNORE INTO bot_config(bot,owner_id) VALUES(?,'ana')", (bot,)).rowcount:
            BS.write(c, bot, {})
    document = json.loads(
        c.execute("SELECT readiness FROM runners_with_state WHERE id=?", (runner,)).fetchone()[0] or "{}"
    )
    document.setdefault("bots", {}).update({bot: {"ready": True} for bot in bots})
    c.execute("UPDATE runner_states SET readiness=? WHERE runner_id=?", (json.dumps(document), runner))


def test_refusal_quarantine_explains_the_claim_hold_and_matches_bot_status(environment):
    api = environment()
    runner = silent_computer(api, 0)
    words = "Only a person changes a task number; leave the requested number for the person managing this bot."
    with api.app.state.store.transaction() as c:
        claimable(c, runner, "helper")
        for _ in range(H.QUARANTINE_AT + 1):
            with pytest.raises(H.Refused):
                H.refuse(c, "bot:helper", "identity", words)
        assert H.bot(c, "helper")["state"] == "quarantined"
        c.execute(
            "UPDATE holds SET updated_at='2030-10-26T23:55:00Z', until_at='2030-10-27T00:55:00.000000Z' "
            "WHERE kind='quarantine' AND holdable_id='helper'"
        )
    body, checks = health_of(api)
    [held] = body["stuck"]
    status = api.get("/api/v2/status", headers=signed_in()).json()["bots"]
    quarantine = next(row for row in status if row["bot"] == "helper")["quarantine"]
    assert held["reason"] == "quarantined" and held["why"] == quarantine["why"]
    assert quarantine["auto"] and quarantine["resumes_at"] == "2030-10-27T00:55:00.000000Z"
    assert "rule 8; 10 repeated refusals today" in held["why"]
    assert "2030-10-27 00:55 UTC" in held["why"] and "resumes by itself" in held["why"]
    assert "Refused write (identity): " + words in held["why"]
    assert "Agent Ops must review" not in held["why"]
    assert "a person who manages it can clear it sooner" in held["why"]
    # Both the summary report and its diagnostic items must exclude manager-only refused words. The quarantine is its
    # own Health check, not part of the queue check.
    assert checks["quarantine"]["status"] == "bad" and "Quarantined" in checks["quarantine"]["summary"]
    assert words not in json.dumps(checks["quarantine"])
    assert "Refused write" not in json.dumps(checks["quarantine"])
    assert "Quarantined" not in json.dumps(checks["queue"])
    # Agent Ops reviews a quarantine, so it stays on Health and never turns the person's status dot red.
    issue = next(
        row
        for row in api.get("/api/v2/operations", headers=signed_in()).json()["issues"]
        if row["bot"] == "helper" and row["kind"] == "bot"
    )
    assert issue["needs_person"] is False


def test_manual_quarantine_has_no_lift_promise_and_other_holds_keep_their_explanation(environment):
    api = environment()
    runner = silent_computer(api, 0)
    with api.app.state.store.transaction() as c:
        claimable(c, runner, "helper")
        H.quarantine(c, "helper", "A person is checking its work")
    [held] = health_of(api)[0]["stuck"]
    status = api.get("/api/v2/status", headers=signed_in()).json()["bots"]
    quarantine = next(row for row in status if row["bot"] == "helper")["quarantine"]
    assert held["why"] == quarantine["why"] == "Quarantined until a person clears it."
    assert not quarantine["auto"] and quarantine["resumes_at"] is None
    with api.app.state.store.transaction() as c:
        H.status_set(c, "human:morgan", "helper", state="active", reason="Checked")
        H.status_set(c, "human:morgan", "helper", state="paused", reason="Waiting")
    body, checks = health_of(api)
    [paused] = body["stuck"]
    assert paused["reason"] == "paused"
    assert paused["why"] == "Paused: its owner or Agent Ops must resume it"
    assert paused["why"] in checks["queue"]["items"][0]["text"]


def test_quarantine_refused_words_keep_manager_access_and_mask_secrets(environment):
    api = environment()
    runner = silent_computer(api, 0)
    with api.app.state.store.transaction() as c:
        claimable(c, runner, "helper")
        H.quarantine(
            c,
            "helper",
            "10 repeated refusals today",
            refusal={"rule": "identity", "detail": "Private request token=synthetic-private-value"},
        )
    [held] = health_of(api)[0]["stuck"]
    assert "token=[hidden]" in held["why"] and "synthetic-private-value" not in held["why"]
    reader = as_person(api, "quinn")
    status = api.get("/api/v2/status", headers=reader).json()["bots"]
    why = next(row for row in status if row["bot"] == "helper")["quarantine"]["why"]
    assert "resumes by itself" in why and "Refused write" not in why and "Private request" not in why
    [held] = health_of(api, reader)[0]["stuck"]
    assert held["why"] == why


def test_an_interrupted_run_fence_explains_a_busy_bot_queue(environment, monkeypatch):
    from backend import execution, health, start_places

    api = environment()
    runner = enrolled(api)
    heartbeat(api, runner)
    add_bot(api, "helper")
    old = H.shift(H.now(), minutes=-30)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('helper',?,1,?,'t')",
            (runner, H.now()),
        )
        claimable(c, runner, "helper")
        owner = "human:" + c.execute("SELECT id FROM humans ORDER BY id LIMIT 1").fetchone()[0]
        task = H.task_create(c, owner, "Interrupted task", "", "bot:helper", private=False)
        interrupted = H.task_comment(c, owner, task["id"], "interrupted work", session=task["owner_id"])
        interrupted_job = c.execute("SELECT id FROM jobs WHERE message_id=?", (interrupted["id"],)).fetchone()["id"]
        c.execute("UPDATE jobs SET state='uncertain',created_at=? WHERE id=?", (old, interrupted_job))
        H.task_comment(c, owner, task["id"], "queued behind interrupted work", session=task["owner_id"])
        c.execute("UPDATE jobs SET created_at=? WHERE bot_id='helper' AND state='queued'", (old,))

        running_chat = H.open_conversation(c, owner, [owner, "bot:helper"], kind="chat")
        H._write_message(c, owner, "bot:helper", "running turn", running_chat, "say", {}, None, None)
        running_job = c.execute(
            "SELECT id FROM jobs WHERE bot_id='helper' AND state='queued' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()["id"]
        c.execute("UPDATE jobs SET state='running' WHERE id=?", (running_job,))
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,started_at) "
            "VALUES('helper-running',?,'helper',?,1,'x','running',?,?,?)",
            (running_job, runner, H.shift(H.now(), hours=1), H.now(), H.now()),
        )
        online = {r["id"] for r in runner_online.online_rows(c)}
        monkeypatch.setattr(execution, "bot_claimable", lambda *args, **kwargs: ("lane_held", None, False))

        [row] = health._waiting(c, online)[1]
        assert row["bot"] == "helper" and row["queued"] == 0 and row["dead"] >= 1 and row["reason"] == "uncertain"

        # Removing the fenced-only override reproduces the old, misleading busy reason.
        original = health._fenced_queue_reason
        monkeypatch.setattr(
            health, "_fenced_queue_reason", lambda row, refused, first, person: (refused, first, person)
        )
        [without_override] = health._waiting(c, online)[1]
        assert without_override["reason"] == "busy"
        monkeypatch.setattr(health, "_fenced_queue_reason", original)

        # With every slot occupied, no_slot is the truthful immediate wait reason, while dead stays explicit. One running
        # turn fills the computer's only place, so it is full at the default claim bound (2 x the limit, not reached).
        c.execute("UPDATE runner_states SET capacity=1 WHERE runner_id=?", (runner,))
        [full] = health._waiting(c, online)[1]
        assert (full["reason"], full["wait_reason"]) == ("busy", "no_slot") and full["dead"] >= 1


def fenced_task_jobs(c, bot, created):
    """A task for `bot` with an interrupted run on it: the IDs of its jobs queued behind that run (Pipeline's `dead`)."""
    before = {r["id"] for r in c.execute("SELECT id FROM jobs WHERE bot_id=? AND state='queued'", (bot,))}
    owner = "human:" + c.execute("SELECT id FROM humans ORDER BY id LIMIT 1").fetchone()[0]
    task = H.task_create(c, owner, "Interrupted task", "", "bot:" + bot, private=False)
    interrupted = H.task_comment(c, owner, task["id"], "interrupted work", session=task["owner_id"])
    c.execute("UPDATE jobs SET state='uncertain',created_at=? WHERE message_id=?", (created, interrupted["id"]))
    H.task_comment(c, owner, task["id"], "queued behind interrupted work", session=task["owner_id"])
    jobs = [
        r["id"]
        for r in c.execute("SELECT id FROM jobs WHERE bot_id=? AND state='queued'", (bot,))
        if r["id"] not in before
    ]
    c.executemany("UPDATE jobs SET created_at=? WHERE id=?", [(created, job) for job in jobs])
    return jobs


def test_work_held_on_purpose_behind_an_interrupted_run_is_not_stuck(environment):
    """Pipeline counts a held job behind an interrupted run as dead, but the claim never reads held work: a bot whose
    only waiting work is held on purpose is neither stuck nor slow, however old it is."""
    from backend import health

    api = environment()
    runner = enrolled(api)
    heartbeat(api, runner)
    add_bot(api, "helper")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('helper',?,1,?,'t')",
            (runner, H.now()),
        )
        claimable(c, runner, "helper")
        jobs = fenced_task_jobs(c, "helper", H.shift(H.now(), minutes=-30))
        online = {r["id"] for r in runner_online.online_rows(c)}
        # Unheld, the fenced work is stuck behind the interrupted run until someone reviews it.
        [row] = health._waiting(c, online)[2]
        assert (row["bot"], row["reason"], row["queued"], row["dead"]) == ("helper", "uncertain", 0, len(jobs))
        c.executemany("UPDATE jobs SET held=1 WHERE id=?", [(job,) for job in jobs])
        assert health._waiting(c, online)[1:] == ([], [])


def test_a_silent_computer_splits_its_queue_as_pipeline_does(environment):
    """Behind a computer that stopped checking in, work an interrupted run fences is not counted as queued."""
    from backend import health

    api = environment()
    silent_computer(api, 1900)
    with api.app.state.store.transaction() as c:
        jobs = fenced_task_jobs(c, "helper", H.now())
        [computer] = health.silent_computers(c)
    assert jobs and (computer["queued"], computer["dead"]) == (1, len(jobs))


def test_a_persons_message_waiting_two_minutes_on_a_computer_with_room_is_stuck(environment):
    """Someone is sitting there waiting for the reply: two minutes, not the fifteen other queued work gets."""
    from backend import health

    api = environment()
    runner = enrolled(api)
    heartbeat(api, runner)
    add_bot(api, "ops")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('ops',?,1,?,'t')",
            (runner, H.now()),
        )
        claimable(c, runner, "ops")
        owner = "human:" + c.execute("SELECT id FROM humans ORDER BY id LIMIT 1").fetchone()[0]
        chat = H.open_conversation(c, owner, [owner, "bot:ops"], kind="chat")
        H._write_message(c, owner, "bot:ops", "hello?", chat, "say", {}, None, None)
        online = {r["id"] for r in runner_online.online_rows(c)}
        assert health._waiting(c, online)[1] == []  # just sent
        c.execute("UPDATE jobs SET created_at=? WHERE bot_id='ops'", (H.shift(H.now(), minutes=-3),))
        [row] = health._waiting(c, online)[1]
        assert row["bot"] == "ops" and row["reason"] == "slow"
        c.execute("UPDATE messages SET sender_id='bot:helper' WHERE conversation_id=?", (chat["id"],))
        assert health._waiting(c, online)[1] == []  # a bot's request gets the usual fifteen


def test_work_a_computer_holds_while_it_waits_to_update_is_the_update_not_a_tico_bug(environment):
    """Past its drain a computer due an update claims nothing while any turn runs: its queued work waits on that."""
    from backend import health, maintenance_health

    api = environment()
    runner = enrolled(api)
    heartbeat(api, runner)
    add_bot(api, "ops")
    add_bot(api, "dev")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET label='Team box' WHERE id=?", (runner,))
        for bot in ("ops", "dev"):
            c.execute(
                "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'t')",
                (bot, runner, H.now()),
            )
        claimable(c, runner, "ops", "dev")
        owner = "human:" + c.execute("SELECT id FROM humans ORDER BY id LIMIT 1").fetchone()[0]
        for bot in ("ops", "dev"):
            chat = H.open_conversation(c, owner, [owner, "bot:" + bot], kind="chat")
            H._write_message(c, owner, "bot:" + bot, "hello?", chat, "say", {}, None, None)
        job = c.execute("SELECT id FROM jobs WHERE bot_id='dev'").fetchone()["id"]
        c.execute("UPDATE jobs SET state='leased' WHERE id=?", (job,))
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at) "
            "VALUES('a-dev',?,'dev',?,1,'x','running',?,?)",
            (job, runner, H.shift(H.now(), hours=1), H.now()),
        )
        c.execute("UPDATE jobs SET created_at=? WHERE bot_id='ops'", (H.shift(H.now(), minutes=-30),))
        online = {r["id"] for r in runner_online.online_rows(c)}
        [row] = health._waiting(c, online)[2]
        assert row["bot"] == "ops" and row["reason"] == "slow"  # nothing says it is updating: a bug
        c.execute(
            "INSERT INTO runner_versions(runner_id,release,kind,update_state,update_target,reported_at) "
            "VALUES(?,'0.6.451','docker','waiting','0.6.452',?)",
            (runner, H.now()),
        )
        [row] = health._waiting(c, online)[2]
        assert row["reason"] == "updating" and row["running"] == 1 and row["target"] == "0.6.452"
        [turn] = row["turns"]
        assert turn["run"] == "a-dev" and turn["bot"] == "dev" and turn["task_title"] == ""  # a chat: no task
        since = turn["since"][11:16]
        found = {f["check_id"]: f for f in maintenance_health.findings(c, api.app.state.store.settings)}
    assert "queue_idle" not in found
    held = found["runner_outdated"]
    assert held["kind"] == maintenance_health.SETUP
    assert (
        f"Team box is holding new work to update to Tico 0.6.452: it starts once dev's turn (running since {since} "
        "UTC) ends; it holds 1 queued job(s) for ops."
    ) in held["detail"]
    # Nothing to update by hand, and nothing to watch: Agent Ops is told not to hold its own computer watching this one.
    assert "Agent Ops: update the runner" not in held["fix"] and "record the wait" in held["fix"]
    assert "person's choice" in held["fix"]
    body, checks = health_of(api)
    [stuck] = body["stuck"]
    assert stuck["reason"] == "updating" and stuck["why"].startswith("Team box is holding new work to update")
    assert stuck["why"].endswith(health.OUTSIDE_WAIT)
    assert checks["queue"]["status"] == "warn"
    # Anything else wrong with the update still asks Agent Ops to update it: an error, an incompatible release, or an
    # update under way with no running turn to wait for (the updater itself may be stuck).
    store = api.app.state.store

    def fix(**change):
        with store.transaction() as c:
            c.execute(
                "UPDATE runner_versions SET " + ",".join(f"{k}=?" for k in change) + " WHERE runner_id=?",
                (*change.values(), runner),
            )
            found = {f["check_id"]: f for f in maintenance_health.findings(c, store.settings)}["runner_outdated"]["fix"]
            c.execute(
                "UPDATE runner_versions SET release='0.4.46',update_state='waiting',update_error='' WHERE runner_id=?",
                (runner,),
            )
        return found

    assert fix(update_error="could not start the update: OSError").startswith(
        "Agent Ops: update the runner on Team box"
    )
    assert "No local work needs a decision" in fix(
        update_state="blocked",
        update_error="only flattened Tico links: AGENTS.md; repaired automatically on the next update",
    )
    assert fix(update_state="blocked", update_error="the checkout has 1 changed file: AGENTS.md").startswith(
        "Agent Ops: update"
    )
    assert fix(release="0.0.1").startswith("Agent Ops: update the runner on Team box")
    with store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed' WHERE id='a-dev'")
    assert fix(update_state="updating").startswith("Agent Ops: update the runner on Team box")


def test_the_update_hold_names_each_turn_by_bot_task_and_start_but_never_a_private_task(environment):
    """TK-SHNKOY4E: a Mac held its update ~28 min behind one Agent Ops turn that watched another computer's update.
    Health names the bot, its task and when it started, so a person can tell that turn from real work."""
    from backend import health

    api = environment()
    runner = enrolled(api)
    heartbeat(api, runner)
    for bot in ("ops", "botops", "audit"):
        add_bot(api, bot)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET label='Mac' WHERE id=?", (runner,))
        c.execute("UPDATE bots SET display_name='Agent Ops' WHERE id='botops'")
        for bot in ("ops", "botops", "audit"):
            c.execute(
                "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'t')",
                (bot, runner, H.now()),
            )
        owner = "human:" + c.execute("SELECT id FROM humans ORDER BY id LIMIT 1").fetchone()[0]
        for bot in ("ops", "botops", "audit"):
            chat = H.open_conversation(c, owner, [owner, "bot:" + bot], kind="chat")
            H._write_message(c, owner, "bot:" + bot, "hello?", chat, "say", {}, None, None)
        started = {"audit": H.shift(H.now(), minutes=-5), "botops": H.shift(H.now(), minutes=-28)}  # newest first
        run = {"audit": "a-audit", "botops": "b-agent-ops"}  # ids and slugs sort newest first too: only `since` orders
        for bot, since in started.items():
            job = c.execute("SELECT id FROM jobs WHERE bot_id=?", (bot,)).fetchone()["id"]
            c.execute("UPDATE jobs SET state='leased' WHERE id=?", (job,))
            c.execute(
                "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,"
                "started_at) VALUES(?,?,?,?,1,?,'running',?,?,?)",
                (run[bot], job, bot, runner, "x" + bot, H.shift(H.now(), hours=1), since, since),
            )
        watch = H.task_create(c, "bot:botops", "Watch HotMic's update to 0.3.48", "x", "bot:botops", lint=False)
        secret = H.task_create(c, "bot:audit", "Private release gate", "x", "bot:audit", lint=False, private=True)
        c.execute("UPDATE attempts SET task_id=? WHERE id='b-agent-ops'", (watch["id"],))
        c.execute("UPDATE attempts SET task_id=? WHERE id='a-audit'", (secret["id"],))
        c.execute("UPDATE jobs SET created_at=? WHERE bot_id='ops'", (H.shift(H.now(), minutes=-30),))
        c.execute(
            "INSERT INTO runner_versions(runner_id,release,kind,update_state,update_target,reported_at) "
            "VALUES(?,'0.3.46','mac','waiting','0.3.48',?)",
            (runner, H.now()),
        )
        online = {r["id"] for r in runner_online.online_rows(c)}
        [row] = health._waiting(c, online)[2]
        assert row["reason"] == "updating" and row["running"] == 2
        agent_ops, qa = row["turns"]  # oldest first
        assert (agent_ops["bot"], agent_ops["run"], agent_ops["task"], agent_ops["task_title"]) == (
            "botops",
            "b-agent-ops",
            watch["id"],
            "Watch HotMic's update to 0.3.48",
        )
        assert (qa["bot"], qa["task"], qa["task_title"]) == ("audit", "", "")  # its only task is private
        words = health.updating_words(row)
        assert words.startswith(
            "Mac is holding new work to update to Tico 0.3.48: it starts once 2 running turns "
            f"end: Agent Ops's turn (running since {started['botops'][11:16]} UTC); audit's turn"
        )
        assert "Private release gate" not in words and words.endswith(health.OUTSIDE_WAIT)
        one = {**row, "turns": row["turns"][:1], "running": 1}
        assert (
            f"it starts once Agent Ops's turn on \u201cWatch HotMic's update to 0.3.48\u201d (running since "
            f"{started['botops'][11:16]} UTC) ends. {health.OUTSIDE_WAIT}"
        ) in health.updating_words(one)

        # Health says it to each caller as they may read it: a bot whose activity they may not read is "another
        # bot", and a task hidden from them (auth.task_sql) is not named (Senior review of PR 638).
        class Access:
            def __init__(self, unreadable, tasks):
                self.unreadable, self.tasks = unreadable, tasks

            def unreadable_bots(self, c, who):
                return self.unreadable

            def task_sql(self, c, who):
                return self.tasks

        def why(auth):
            [out] = health._stuck(c, [{**one, "runtime": ""}], online, None, False, auth)
            return out["why"]

        since = started["botops"][11:16]
        assert f"Agent Ops's turn on \u201cWatch HotMic" in why(Access(set(), "1"))
        assert f"once another bot's turn (running since {since} UTC) ends" in why(Access({"botops"}, "1"))
        assert f"once Agent Ops's turn (running since {since} UTC) ends" in why(Access(set(), "0"))
        assert f"once another bot's turn (running since {since} UTC) ends" in why(None)
        assert "Watch HotMic" not in why(Access({"botops"}, "1")) + why(Access(set(), "0")) + why(None)


def test_health_names_queued_bot_for_bot_reader(environment, monkeypatch):
    api = environment()
    runner = enrolled(api)
    add_bot(api, "helper")
    add_bot(api, "observer")
    api.app.state.store.settings.test_identities["observer-bot"] = Identity("bot:observer", "bot", agent="hermes")
    old = H.shift(H.now(), hours=-3)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO agents(bot,harness,token_hash,created_at,created_by) VALUES('observer','hermes','x',?,'human:ana')",
            (H.now(),),
        )
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('helper',?,1,?,'t')",
            (runner, H.now()),
        )
        c.execute("UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (H.now(), runner))
        cv = H.open_conversation(c, 'human:morgan', ['human:morgan', 'bot:helper'], kind='chat')
        H._write_message(c, 'human:morgan', 'bot:helper', 'check the queue', cv, 'say', {}, None, None)
        c.execute("UPDATE jobs SET created_at=? WHERE bot_id='helper'", (old,))
        tasks = [
            H.task_create(c, 'human:morgan', title, '', 'bot:helper', private=False)
            for title in ('Repair the queue', 'Check the diagnosis')
        ]
        for task in tasks:
            c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (old, task['id']))
        c.execute("UPDATE bots SET state='paused' WHERE slug='helper'")
    headers = signed_in('observer-bot')
    body, checks = health_of(api, headers)
    [queued] = checks['queue']['items']
    assert (queued['bot'], queued['queued'], queued['oldest'], queued['oldest_minutes'], queued['reason']) == (
        'helper',
        3,
        old,
        180,
        'paused',
    )
    assert queued['fix'] == 'tico run list helper' and queued['fixes']
    issues = api.get('/api/v2/health/issues', headers=headers).json()['issues']
    assert next(i for i in issues if i['kind'] == 'queue') == {**queued, 'kind': 'queue', 'severity': 'high'}

    # Capacity stays an explained queue; bots no longer receive a no-slot alert.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE slug='helper'")
        claimable(c, runner, 'helper')
        c.execute("UPDATE runner_states SET capacity=1 WHERE runner_id=?", (runner,))
        H._write_message(c, 'human:morgan', 'bot:helper', 'one more request', cv, 'say', {}, None, None)
        job = c.execute("SELECT id FROM jobs WHERE bot_id='helper' ORDER BY created_at DESC LIMIT 1").fetchone()[0]
        c.execute("UPDATE jobs SET state='running' WHERE id=?", (job,))
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at) "
            "VALUES('helper-running',?,'helper',?,1,'x','running',?,?)",
            (job, runner, H.shift(H.now(), hours=1), H.now()),
        )
    from backend import start_places

    monkeypatch.setattr(start_places, "LIVE_CAP_FACTOR", 1)  # one running turn fills the computer
    queue = health_of(api, headers)[1]['queue']
    assert queue['status'] == 'info' and not queue.get('items')
    issues = api.get('/api/v2/health/issues', headers=headers).json()['issues']
    assert not any(i['kind'] == 'queue' and i['reason'] == 'no_slot' for i in issues)


def test_a_status_the_loop_has_not_checked_for_too_long_is_a_warning_then_bad(monkeypatch):
    from types import SimpleNamespace

    from backend import health

    remote = SimpleNamespace(loopback=False)
    backup = lambda checked: {
        "mode": "remote",
        "target_kind": "s3",
        "last_replicated_at": H.now(),
        "checked_at": checked,
    }
    check_at = lambda minutes: health._backups({"backup": backup(H.shift(H.now(), minutes=-minutes))}, remote)
    monkeypatch.delenv("TICO_BACKUP_SYNC_INTERVAL", raising=False)
    assert check_at(5)["status"] == "ok"
    stale = check_at(15)
    assert stale["status"] == "warn" and stale["summary"].startswith("Backup status not checked since ")
    # a clock time, not the ISO stamp; past midnight UTC it carries the day too ("since Nov 13 23:56 UTC;")
    assert re.search(r"since ([A-Z][a-z]{2} \d{1,2} )?\d\d:\d\d UTC;", stale["summary"])
    assert check_at(120)["status"] == "bad"


def test_a_pile_up_is_judged_against_two_sync_intervals_of_local_files(monkeypatch):
    from types import SimpleNamespace

    from backend import health

    remote = {"mode": "remote", "target_kind": "s3", "last_replicated_at": H.now()}
    check = lambda unsent: health._backups(
        {"backup": {**remote, "unsent_files": unsent}}, SimpleNamespace(loopback=False)
    )
    monkeypatch.setenv("TICO_BACKUP_SYNC_INTERVAL", "1m")
    assert check(1000)["status"] == "ok" and check(1001)["status"] == "warn"
    monkeypatch.setenv(
        "TICO_BACKUP_SYNC_INTERVAL", "1h"
    )  # a busy database writes about 3,600 files an hour; the limit is 7,200
    assert check(3600)["status"] == "ok" and check(7200)["status"] == "ok"
    stuck = check(7201)
    assert stuck["status"] == "warn" and "7,201 unsent files" in stuck["summary"]


def test_batched_computer_load_and_overload_reads_answer_what_each_computer_read_would(environment):
    """Health and the computers list read every computer's load and overload in one pass (performance.py); each
    answer must be the one that computer's own read gives: off, revoked, calm, overloaded and recently overloaded."""
    from backend import performance

    api = environment()
    now = 1_800_000_000
    busy, off, calm, revoked = enrolled(api), "r-off", "r-calm", "r-gone"
    with api.app.state.store.transaction() as c:
        for rid in (off, calm, revoked):
            c.execute(
                "INSERT INTO runners(id,label,owner_id,token_hash,created_at) "
                "SELECT ?,?,owner_id,?,created_at FROM runners WHERE id=?",
                (rid, rid, "h" + rid, busy),
            )
            c.execute(
                "UPDATE runner_states SET last_seen_at=(SELECT last_seen_at FROM runner_states WHERE runner_id=?) "
                "WHERE runner_id=?",
                (busy, rid),
            )
        c.execute("UPDATE runners SET performance='off' WHERE id=?", (off,))
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), revoked))
        for rid, cpu in ((busy, 95), (off, 95), (calm, 10), (revoked, 95)):
            for k in range(6):  # six readings a minute apart, the newest just now
                ts = now - 60 * k
                c.execute(
                    "INSERT INTO runner_load_samples VALUES(?,?,?,?,?,?,?,?,?)", (rid, ts, ts, cpu, 90, 100, 0, 0, 1)
                )
        c.execute(
            "INSERT INTO perf_overloads(runner_id,started_at,last_seen_at,ended_at,reasons,cpu_max,mem_max,runs_max) "
            "VALUES(?,?,?,?,'[]',99,99,1)",
            (busy, now - 7200, now - 3600, now - 3500),
        )  # ended long ago
        c.execute(
            "INSERT INTO perf_overloads(runner_id,started_at,last_seen_at,ended_at,reasons,cpu_max,mem_max,runs_max) "
            "VALUES(?,?,?,?,'[]',99,99,1)",
            (busy, now - 900, now - 100, now - 50),
        )  # ended just now
        c.execute(
            "INSERT INTO perf_overloads(runner_id,started_at,last_seen_at,ended_at,reasons,cpu_max,mem_max,runs_max) "
            "VALUES(?,?,?,NULL,'[]',99,99,1)",
            (calm, now - 900, now - 100),
        )  # still open
    ids = [busy, off, calm, revoked]
    with api.app.state.store.read() as c:
        loads = performance.load_statuses(c, ids, now=now)
        overloads = performance.recent_overloads(c, ids, now=now)
        for rid in ids:
            assert loads[rid] == performance.load_status(c, rid, now=now)
            assert overloads[rid] == performance.recent_overload(c, rid, now=now)
    assert loads[busy]["overloaded"] and not loads[off]["overloaded"] and loads[off]["latest_sample"] is None
    assert not loads[calm]["overloaded"] and loads[calm]["latest_sample"]["cpu_pct"] == 10
    assert not loads[revoked]["overloaded"]
    assert overloads[busy]["ended_at"] == now - 50 and overloads[calm]["ended_at"] is None
    assert overloads[off] is None and overloads[revoked] is None


def _asks(api, owner, askers, start=0):
    """One task for `owner` per entry of `askers`, each filed by that bot, titled apart: its row in their Needs you."""
    with api.app.state.store.transaction() as c:
        for i, asker in enumerate(askers, start=start):
            H.task_create(c, asker, f"Item {i} for {owner}", "x", owner, private=False, lint=False)


def test_a_long_needs_you_is_no_health_finding(environment):
    """Needs you's length is no check (#4762): a 'get under 10' finding filed asks nobody could act on."""
    from backend.maintenance_steps import check_health

    api = environment()
    add_bot(api, "helper")
    _asks(api, "human:morgan", ["bot:helper"] * 26)
    assert not [check for check in health_of(api)[1] if check.startswith("needs_plate")]
    state, notes = api.app.state, {}
    with state.store.read_transaction() as c:
        read, found = check_health._page_findings(c, check_health.context(state.auth, state.store.settings), notes)
    assert read and "page" not in notes  # the page was read: no finding is a real answer
    assert not [f for f in found if "needs_plate" in str(f)]


def test_github_is_a_note_until_a_bot_someone_made_is_backed_up_nowhere_then_clears_once_connected(environment):
    """The built-in bots come with every install, so a team with only them is told GitHub is optional. A bot someone
    made keeps its files and memory on a computer, so the missing backup is a warning with the one fix, and it clears
    once the App is connected and installed."""
    api = environment()
    assert health_of(api)[1]["github"]["status"] == "info"
    add_bot(api, H.RULES_OWNER)  # built in, added once a computer enrolls: not a bot the company made
    assert health_of(api)[1]["github"]["status"] == "info"
    add_bot(api, "helper")
    check = health_of(api)[1]["github"]
    assert check["status"] == "warn"
    assert [fix["href"] for fix in check["fixes"]] == ["#/tools/github"]
    state = api.app.state
    with state.store.transaction() as c:
        state.github_app.save(
            c,
            "human:ana",
            "Acme",
            True,
            {
                "id": 7,
                "slug": "acme-tico",
                "client_id": "Iv1.synthetic",
                "pem": "synthetic-pem",
                "webhook_secret": "whsec-synthetic",
            },
        )
        c.execute("UPDATE github_app SET installation_id=77")
    assert health_of(api)[1]["github"]["status"] == "ok"


def _installed(api):
    """The GitHub App, connected and installed, as an "All repositories" install leaves it: nothing In use."""
    state = api.app.state
    with state.store.transaction() as c:
        state.github_app.save(
            c,
            "human:ana",
            "Acme",
            True,
            {
                "id": 7,
                "slug": "acme-tico",
                "client_id": "Iv1.synthetic",
                "pem": "synthetic-pem",
                "webhook_secret": "whsec-synthetic",
            },
        )
        c.execute("UPDATE github_app SET installation_id=77")


def test_a_company_that_builds_software_with_no_repository_in_use_is_told_where_to_choose_one(environment):
    """Nov 22, Acme: GitHub was connected on "All repositories" and a Builder was there, but nothing was In use, so a
    feature reached In development with nowhere to write, and Health said Fine. The GitHub line now says so, with the
    one link to Settings › General's Repositories card; a company that builds no software keeps its Fine."""
    api = environment()
    _installed(api)
    assert health_of(api)[1]["github"] == {
        "id": "github",
        "label": "GitHub",
        "status": "ok",
        "summary": "Connected to Acme.",
        "fixes": [],
    }
    add_bot(api, "builder")
    with api.app.state.store.transaction() as c:
        BS.update(c, "builder", {"template": "builder"})
    check = health_of(api)[1]["github"]
    assert (check["status"], check["summary"]) == (
        "warn",
        "Connected to Acme, but no repository is in use, so the Builder has nowhere to write.",
    )
    assert check["fixes"] == [
        {"label": "Choose a repository", "href": "#/settings/general/set-repos", "tab": "", "click": ""}
    ]
    with api.app.state.store.transaction() as c:  # a bot's own repository is not where the product is built
        c.execute("INSERT INTO repositories(full_name,enabled,bot_repo) VALUES('Acme/bot-builder',1,1)")
    assert health_of(api)[1]["github"]["status"] == "warn"
    with api.app.state.store.transaction() as c:  # one Add on Not in use
        c.execute("INSERT INTO repositories(full_name,enabled,bot_repo) VALUES('Acme/app',1,0)")
    assert (health_of(api)[1]["github"]["status"], health_of(api)[1]["github"]["summary"]) == (
        "ok",
        "Connected to Acme.",
    )


def test_work_its_tasks_snooze_holds_is_work_queueing_not_a_stuck_bot(environment):
    """Tico Team, Nov 11: Health warned that Reviewer 2's job had been queued 17 minutes when its task was snoozed. The
    snooze holds it on purpose (task_wait) until it ends; on an awake computer, as on a sleeping cloud machine, that is
    work waiting on purpose, never a stuck bot."""
    api = environment()
    runner = enrolled(api)
    heartbeat(api, runner)
    add_bot(api, "ops")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('ops',?,1,?,'t')",
            (runner, H.now()),
        )
        claimable(c, runner, "ops")
        owner = "human:" + c.execute("SELECT id FROM humans ORDER BY id LIMIT 1").fetchone()[0]
        task = H.task_create(c, owner, "Wait for a decision", "", "bot:ops", private=False, lint=False)
        c.execute("UPDATE jobs SET state='completed' WHERE bot_id='ops' AND state='queued'")
        notice = H._wake(c, H.task(c, task["id"]), "bot:ops", "A related task moved.", {"wake": "update"})
        H.task_snooze(c, owner, task["id"], "Approve the plan first.")
        c.execute(
            "UPDATE jobs SET state='queued', created_at=? WHERE message_id=?",
            (H.shift(H.now(), minutes=-30), notice["id"]),
        )
        online = {r["id"] for r in runner_online.online_rows(c)}
        _, slow, stuck = health._waiting(c, online)
        assert stuck == [] and [(row["bot"], row["reason"], row.get("resting")) for row in slow] == [
            ("ops", "task_wait", True)
        ]


def _refused_for_13_hours(c, settings, bot):
    """The bot's claim refusal as the scheduler records it, with its start moved back 13 hours: what Health's 12-hour
    queued-work check (queue_refused) reports, or [] when its claim refuses nothing it should."""
    from backend import queue_refusals as Q

    Q.observe(c, settings)
    row = Q.state(c, bot)
    if row:
        c.execute(
            "UPDATE registry_metadata SET value=? WHERE key=?",
            (H._dump({**row, "since": H.shift(H.now(), hours=-13)}), Q.KEY + bot),
        )
    return [(value["bot"], value["reason"]) for value in Q.aged(c, settings)]


def test_work_its_tasks_snooze_holds_is_never_refused_for_12_hours(environment):
    """Acme, Nov 17: Health's 12-hour queued-work check opened a task on its Product Manager every hour for a job
    its task's snooze held on purpose (task_wait), while the slow-queue check called the same job resting. Only
    ending the snooze cleared it. A snoozed task's notice is now never an aged refusal; any other refusal of the same
    job still is."""
    from backend.tests.helpers.run_failures import failing

    api = environment()
    runner = enrolled(api)
    heartbeat(api, runner)
    add_bot(api, "ops")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('ops',?,1,?,'t')",
            (runner, H.now()),
        )
        claimable(c, runner, "ops")
        owner = "human:" + c.execute("SELECT id FROM humans ORDER BY id LIMIT 1").fetchone()[0]
        task = H.task_create(c, owner, "Wait for a decision", "", "bot:ops", private=False, lint=False)
        c.execute("UPDATE jobs SET state='completed' WHERE bot_id='ops' AND state='queued'")
        notice = H._wake(c, H.task(c, task["id"]), "bot:ops", "A related task moved.", {"wake": "update"})
        H.task_snooze(c, owner, task["id"], "Approve the plan first.")
        c.execute(
            "UPDATE jobs SET state='queued', created_at=? WHERE message_id=?",
            (H.shift(H.now(), hours=-14), notice["id"]),
        )
        assert _refused_for_13_hours(c, api.app.state.store.settings, "ops") == []
        online = {r["id"] for r in runner_online.online_rows(c)}
        _, slow, stuck = health._waiting(c, online)
        assert stuck == [] and [(row["bot"], row["reason"], row.get("resting")) for row in slow] == [
            ("ops", "task_wait", True)
        ]
        # The snooze ends and the same job is refused for another reason: the bot is held for its failed runs. That
        # is still reported after 12 hours.
        H.task_unsnooze(c, owner, task["id"])
        failing(c, "ops", 3, held_at=H.shift(H.now(), hours=-14), probe_at=H.shift(H.now(), days=2))
        assert c.execute("SELECT state FROM jobs WHERE message_id=?", (notice["id"],)).fetchone()[0] == "queued"
        assert [
            (bot, reason != "task_wait")
            for bot, reason in _refused_for_13_hours(c, api.app.state.store.settings, "ops")
        ] == [("ops", True)]


def test_a_rejected_sign_in_says_when_in_clock_time_never_an_iso_stamp():
    from backend import health

    text = health._rejected_summary([("Mac mini", "Claude Code", H.now(), "invalid key", "credentials", "r1")])
    assert not re.search(r"\d{4}-\d\d-\d\dT", text), text
    assert re.search(r" at \d\d:\d\d UTC: invalid key", text), text


@pytest.mark.parametrize("other_login", ["ready", "credentials", None])
def test_rejected_logins_link_to_their_credential_sources(environment, other_login):
    api = environment()
    failed = enrolled(api)
    add_bot(api, "helper")
    heartbeat(
        api,
        failed,
        runtimes={
            "codex": {
                "installed": True,
                "authenticated": "rejected",
                "credential_source": "computer",
            }
        },
    )
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('helper',?,1,?,'t')",
            (failed, H.now()),
        )
    if other_login:
        from backend.tests.helpers.onboarding import machine

        other = machine(api, label="Other computer")
        runtimes = (
            SIGNED_IN
            if other_login == "ready"
            else {
                "codex": {"installed": True, "authenticated": "rejected", "credential_source": other_login},
            }
        )
        heartbeat(api, other["runner_id"], runtimes=runtimes)
    check = health_of(api)[1]["models"]
    assert check["status"] == ("warn" if other_login == "ready" else "bad")
    expected = ["#/tools/keys?show=credentials"] if other_login == "credentials" else []
    assert [f["href"] for f in check["fixes"]] == [*expected, "#/bot/helper/computer"]


def test_token_use_names_a_deleted_bot_deleted_bot_never_its_id(environment):
    api = environment()
    gone = "01a1cdda-6f96-7593-be09-719b45a9df76"  # its usage stays after the bot's row is gone
    api.app.state.store.settings.token_alert_input = 1000
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO attempts(id,bot_id,created_at) VALUES('t1',?,?)", (gone, H.now()))
        segment(c, "t1", input_tokens=1100)
    summary = health_of(api)[1]["tokens"]["summary"]
    assert summary.startswith("Deleted bot: 1,100 uncached input tokens") and gone not in summary


def test_a_computers_readiness_is_read_and_parsed_once_however_many_of_its_bots_health_asks_about(
    environment, monkeypatch
):
    """Health asks about each bot a computer hosts: its readiness document is read once a computer, never beside each
    assignment (a 100 KiB document times 181 bots was 17.7 MiB of copies a pass), and parsed once for the claim's
    reasons too."""
    from backend import execution, store as S

    api = environment()
    runner = enrolled(api)
    heartbeat(api, runner)
    bots = ("ops", "dev", "qa")
    for bot in bots:
        add_bot(api, bot)
    with api.app.state.store.transaction() as c:
        for bot in bots:
            c.execute(
                "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'t')",
                (bot, runner, H.now()),
            )
        claimable(c, runner, *bots)
        owner = "human:" + c.execute("SELECT id FROM humans ORDER BY id LIMIT 1").fetchone()[0]
        for bot in bots:
            chat = H.open_conversation(c, owner, [owner, "bot:" + bot], kind="chat")
            H._write_message(c, owner, "bot:" + bot, "hello?", chat, "say", {}, None, None)
        c.execute("UPDATE jobs SET created_at=?", (H.shift(H.now(), minutes=-30),))
    parsed, real = [], S.readiness_document

    def counted(value):
        if isinstance(value, (str, bytes)):  # a document already parsed is passed through as it is
            parsed.append(value)
        return real(value)

    monkeypatch.setattr(S, "readiness_document", counted)
    monkeypatch.setattr(execution, "readiness_document", counted)
    monkeypatch.setattr(health, "readiness_document", counted, raising=False)
    seen = []
    with api.app.state.store.read_transaction() as c:
        online = {r["id"] for r in runner_online.online_rows(c)}
        c.set_trace_callback(seen.append)
        slow = health._waiting(c, online)[1]
        health._missing_tool_credentials(c, online)
        health.missing_repositories(c, online)
        c.set_trace_callback(None)
    assert sorted(row["bot"] for row in slow) == sorted(bots)
    # Once for Health and the claim's reasons, and once by the login holds' own lookup of the computer's sign-ins
    # (login_holds.canonical); each bot's own parse made nine.
    assert len(parsed) <= 2, len(parsed)
    assert not [sql for sql in seen if "readiness FROM assignments" in " ".join(sql.split())]


def test_a_patch_of_health_datetime_reaches_quiet_minutes(monkeypatch):
    from datetime import datetime, timezone

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 30, 12, 0, tzinfo=tz)

    assert health.quiet_minutes is health_fleet.quiet_minutes
    monkeypatch.setattr(health, "datetime", Frozen)
    assert health.quiet_minutes("2026-11-30T11:00:00Z") == 60
    assert health.quiet_minutes("") == 0
    assert health.timezone is timezone


def test_a_patch_of_a_health_helper_reaches_queue_words(monkeypatch):
    row = {"queued": 2, "dead": 0}
    assert "PLURAL" not in health._queue_words(row, 20)
    monkeypatch.setattr(health, "_plural", lambda n, one, many=None: "PLURAL")
    assert "PLURAL" in health._queue_words(row, 20)


def test_a_patch_of_a_name_on_health_reaches_its_own_module(monkeypatch):
    row = {
        "computer": "Mac",
        "running": 1,
        "turns": [{"task_title": "", "name": "Ana", "since": "2026-11-30T04:05:00"}],
    }
    assert health.OUTSIDE_WAIT in health.updating_words(row)
    monkeypatch.setattr(health, "OUTSIDE_WAIT", "OUTSIDE-SENTINEL")
    monkeypatch.setattr(health, "_turn_words", lambda turn, titled=True: "TURN-SENTINEL")
    words = health.updating_words(row)
    assert "OUTSIDE-SENTINEL" in words and "TURN-SENTINEL" in words


def test_a_patch_of_a_constant_on_health_reaches_the_server_checks(monkeypatch):
    assert health._unsent_limit is health_server._unsent_limit
    monkeypatch.setattr(health.replication, "sync_interval_seconds", lambda: 60)
    assert health._unsent_limit() == health.BACKUP_UNSENT_FILES
    monkeypatch.setattr(health, "BACKUP_UNSENT_FILES", 7)
    assert health._unsent_limit() == 120


def test_a_patch_of_one_domain_reaches_another_through_health(monkeypatch):
    # GitHub's unpublished-history check reads the fleet's readiness warnings through health.
    assert (health._unpublished, health._reported) == (health_github._unpublished, health_fleet._reported)
    monkeypatch.setattr(health, "_reported", lambda c, prefix, limit=200: [("ana", f"{prefix}x"), ("bo", "y")])
    assert health._unpublished(None, withheld=("bo",)) == [("ana", health.PUBLISH_WARNING + "x")]
