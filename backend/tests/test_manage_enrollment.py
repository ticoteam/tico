"""The hosted install's offline enrollment uses the existing owner's roster identity."""

import json
import stat

from clients.environments import seed_registry

from backend import manage
from backend.auth import Auth
from backend.config import Settings
from backend.execution import Execution
from backend.models import Enrollment
from backend.store import Store


def test_enrollment_resolves_the_owner_email_to_the_existing_roster_id(tmp_path, monkeypatch, capsys):
    registry = seed_registry(
        tmp_path, "Ana", "ana@acme.example", {"company_name": "Acme", "app_name": "Acme", "assistant_name": "Assistant"}
    )
    monkeypatch.setenv("TICO_REGISTRY_DIR", str(registry))
    store = Store(Settings(db_path=tmp_path / "hub.sqlite", registry_dir=registry))
    store.initialize()
    store.seed()
    out = tmp_path / "enrollment.json"
    manage.main(["enrollment", str(store.settings.db_path), "--owner", "Ana@Acme.Example", "--out", str(out)])
    code = json.loads(out.read_text())
    assert code["owner_id"] == "ana"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert code["code"] not in capsys.readouterr().out
    computer = Execution(store, Auth(store)).enroll(
        Enrollment(code=code["code"], label="Server computer", platform="linux")
    )
    with store.read() as c:
        assert c.execute("SELECT owner_id FROM runners WHERE id=?", (computer["runner_id"],)).fetchone()[0] == "ana"


def test_hosting_digest_is_bound_to_owner_machine_and_one_runner(tmp_path, monkeypatch):
    import hashlib
    import pytest
    from backend.hosting_enrollment import enrollment
    from backend.store import H, Problem

    registry = seed_registry(
        tmp_path, 'Ana', 'ana@acme.example', {'company_name': 'Acme', 'app_name': 'Acme', 'assistant_name': 'Assistant'}
    )
    monkeypatch.setenv('TICO_REGISTRY_DIR', str(registry))
    store = Store(Settings(db_path=tmp_path / 'hub.sqlite', registry_dir=registry))
    store.initialize()
    store.seed()
    auth = Auth(store)
    now = ['2026-10-21T00:00:00Z']
    monkeypatch.setattr(H, 'now', lambda: now[0])
    code, ident, label = 'private-one-time-join-' + 'x' * 32, 'pv-' + 'a' * 16, 'pv-machine'
    hashed = hashlib.sha256(code.encode()).hexdigest()
    assert enrollment(store, auth, ident, hashed, label, 'ana@acme.example') == {'online': False}
    with pytest.raises(Problem):
        enrollment(store, auth, ident, hashed, label, 'other@acme.example')
    with pytest.raises(ValueError):
        enrollment(store, auth, ident, 'b' * 64, label, 'ana@acme.example')
    execution = Execution(store, auth)
    with pytest.raises(Problem):
        execution.enroll(Enrollment(code=code, label='other', platform='linux'))
    with store.read() as c:
        original_expiry = c.execute('SELECT expires_at FROM enrollments').fetchone()[0]
    now[0] = H.shift(now[0], minutes=16)
    assert enrollment(store, auth, ident, hashed, label, 'ana@acme.example', status=True) == {'online': False}
    with store.read() as c:
        assert c.execute('SELECT expires_at FROM enrollments').fetchone()[0] == original_expiry
    with pytest.raises(Problem, match='expired'):
        execution.enroll(Enrollment(code=code, label=label, platform='linux'))
    # Only an explicit registration retry renews an unused expired code.
    enrollment(store, auth, ident, hashed, label, 'ana@acme.example')
    with store.read() as c:
        renewed_expiry = c.execute('SELECT expires_at FROM enrollments').fetchone()[0]
    assert renewed_expiry == H.shift(now[0], minutes=15) and renewed_expiry > original_expiry
    first = execution.enroll(Enrollment(code=code, label=label, platform='linux'))
    again = execution.enroll(Enrollment(code=code, label=label, platform='linux'))
    assert first == again
    now[0] = H.shift(now[0], minutes=1)
    enrollment(store, auth, ident, hashed, label, 'ana@acme.example')
    with store.transaction() as c:
        assert c.execute('SELECT count(*) FROM enrollments').fetchone()[0] == 1
        assert c.execute('SELECT expires_at FROM enrollments').fetchone()[0] == renewed_expiry
        c.execute('UPDATE runner_states SET last_seen_at=? WHERE runner_id=?', (H.now(), first['runner_id']))
    assert enrollment(store, auth, ident, hashed, label, 'ana@acme.example', status=True) == {'online': True}
    now[0] = renewed_expiry
    enrollment(store, auth, ident, hashed, label, 'ana@acme.example')
    with pytest.raises(Problem, match='expired'):
        execution.enroll(Enrollment(code=code, label=label, platform='linux'))
    with store.read() as c:
        assert c.execute('SELECT count(*) FROM runners_with_state').fetchone()[0] == 1
        assert c.execute('SELECT runner_id,expires_at FROM enrollments').fetchone()[:] == (
            first['runner_id'],
            renewed_expiry,
        )
    assert code.encode() not in (tmp_path / 'hub.sqlite').read_bytes()


def test_a_first_import_s_agents_read_every_repository_in_use_unless_the_registry_names_their_access(tmp_path):
    import yaml

    from backend import bot_settings as BS
    from backend.store import H

    registry = seed_registry(
        tmp_path, "Ana", "ana@acme.example", {"company_name": "Acme", "app_name": "Acme", "assistant_name": "Assistant"}
    )
    document = yaml.safe_load((registry / "employees.yaml").read_text())
    entries = {e["name"]: {**document.get("defaults", {}), **e} for e in document["employees"]}
    first, second = sorted(entries)[:2]
    entries[second]["repo_access_mode"] = "own"
    store = Store(Settings(db_path=tmp_path / "hub.sqlite", registry_dir=registry))
    store.initialize()
    store.seed(entries=entries)
    with store.read() as c:
        read = BS.read(c, H.resolve_bot(c, first)["id"])
        assert (read["repo_access_mode"], read["repo_all_access"]) == ("all", "read")
        assert BS.read(c, H.resolve_bot(c, second)["id"])["repo_access_mode"] == "own"


def test_every_command_registers_the_modules_before_it_runs(tmp_path, monkeypatch):
    """An offline command reaches Core's mailbox checks (backend/channel_hooks.py `mail()`) with no create_app: it
    registers the modules itself, so a person it adds or an owner email it changes never meets an empty hook."""
    from backend import channel_hooks

    registry = seed_registry(
        tmp_path, "Ana", "ana@acme.example", {"company_name": "Acme", "app_name": "Acme", "assistant_name": "Assistant"}
    )
    monkeypatch.setenv("TICO_REGISTRY_DIR", str(registry))
    store = Store(Settings(db_path=tmp_path / "hub.sqlite", registry_dir=registry))
    store.initialize()
    store.seed()
    for hook in ("_slack", "_calendar", "_mail"):
        monkeypatch.setattr(channel_hooks, hook, None)
    seen = []
    issue = Execution.issue_enrollment

    def issue_after_registering(self, c, who, body):
        seen.append(channel_hooks.mail())  # what the command's own work meets, not what is left after it
        return issue(self, c, who, body)

    monkeypatch.setattr(Execution, "issue_enrollment", issue_after_registering)
    manage.main(["enrollment", str(store.settings.db_path), "--owner", "ana", "--out", str(tmp_path / "code.json")])
    assert len(seen) == 1
