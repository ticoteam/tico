"""Growth synced sources part 5 (task #310): a file source's signed address, and bot cost. Acme, a home-cleaning
company, has a script that posts its weekly sign-ups sheet, and a bot that works its Referrals channel."""

import hashlib
import hmac

import pytest

from backend.modules.growth import growth_sync as GS
from backend import hubdb as H
from backend import usage_facts
from backend.tests.helpers.api import get, headers, post  # noqa: F401
from backend.tests.helpers.company import bot

NOW = GS.this_month()
LAST = GS._month(GS._index(NOW) - 1)
CSV = f"month,channel,signups\n{LAST},search-ads,131\n{LAST},referrals,12\n"


def setup(api):
    post(api, "growth/channels", {"slug": "search-ads", "name": "Search Ads"})
    post(api, "growth/channels", {"slug": "referrals", "name": "Referrals"})
    return post(
        api,
        "growth/sources",
        {
            "truth_for": "new customers",
            "system": "Signups sheet",
            "sync_kind": "file",
            "sync_map": {"fields": {"new_customers": "signups"}},
        },
        token="ana-test",
    )


def sign(secret, body):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def send(api, sid, body, signature, expected=200):
    r = api.post(f"/api/v2/growth/in/{sid}", content=body, headers={"X-Signature": signature})
    assert r.status_code == expected, r.text
    return r.json()


def cohorts(api, slug):
    return get(api, f"growth/cohorts?channel={slug}&month={LAST}")["cohorts"]


def test_a_script_posting_the_csv_to_the_signed_address_fills_like_an_upload_and_a_bad_signature_writes_nothing(api):
    """AC-5."""
    src = setup(api)
    made = post(api, f"growth/sources/{src['id']}/address", {}, token="ana-test")
    assert made["address"].endswith(f"/api/v2/growth/in/{src['id']}") and made["signing_secret"]
    body = CSV.encode()
    send(api, src["id"], body, "sha256=" + "0" * 64, expected=401)
    send(api, src["id"], body, "", expected=401)
    send(api, src["id"], body, sign("another-secret", body), expected=401)
    assert cohorts(api, "search-ads") == []
    assert get(api, "growth/sources")["sources"][0]["last_good_run"] is None
    result = send(api, src["id"], body, sign(made["signing_secret"], body))
    assert result["ok"] and result["written"] == 2
    assert cohorts(api, "search-ads")[0]["new_customers"] == 131
    listed = get(api, "growth/sources")["sources"][0]
    assert listed["has_address"] is True and "signing_secret" not in listed and listed["health"] == "fresh"


def test_a_new_address_secret_stops_the_old_one_and_a_source_without_one_refuses(api):
    src = setup(api)
    body = CSV.encode()
    send(api, src["id"], body, sign("x", body), expected=404)
    old = post(api, f"growth/sources/{src['id']}/address", {}, token="ana-test")["signing_secret"]
    new = post(api, f"growth/sources/{src['id']}/address", {}, token="ana-test")["signing_secret"]
    send(api, src["id"], body, sign(old, body), expected=401)
    assert send(api, src["id"], body, sign(new, body))["ok"]


def test_bot_cost_is_a_bots_run_cost_on_its_one_channel_and_unknown_when_it_owns_several(api):
    """AC-16."""
    bot(api, "ops")
    bot(api, "cpo")
    post(api, "growth/channels", {"slug": "referrals", "name": "Referrals", "owner_ref": "bot:ops"})
    post(api, "growth/channels", {"slug": "search-ads", "name": "Search", "owner_ref": "bot:cpo"})
    post(api, "growth/channels", {"slug": "podcast", "name": "Podcast", "owner_ref": "bot:cpo"})
    src = post(
        api,
        "growth/sources",
        {"truth_for": "bot cost", "system": "Bot run cost", "sync_kind": "bot_cost", "sync_map": {"fields": {}}},
        token="ana-test",
    )
    assert src["fills"] == ["bot_cost"]
    at = f"{LAST}-10T12:00:00Z"
    with api.app.state.store.transaction() as c:
        for who, usd in (("ops", 1.25), ("ops", 2.0), ("cpo", 4.0)):
            usage_facts.record_run(
                c, {"id": H.new_id(), "bot": who, "task_id": None, "started_at": at}, {"est_cost_usd": usd}, at
            )
    result = post(api, f"growth/sources/{src['id']}/sync", {}, token="ana-test")
    assert result["ok"] and result["written"] == 2
    assert cohorts(api, "referrals")[0]["bot_cost"] == 3.25
    assert cohorts(api, "search-ads") == [] and cohorts(api, "podcast") == []
    assert cohorts(api, "unknown")[0]["bot_cost"] == 4.0
    assert "cpo owns 2 channels" in result["notes"][0]


def test_the_first_bot_cost_run_reaches_back_a_year_and_later_runs_only_three_months(api):
    bot(api, "ops")
    post(api, "growth/channels", {"slug": "referrals", "name": "Referrals", "owner_ref": "bot:ops"})
    src = post(
        api,
        "growth/sources",
        {"truth_for": "bot cost", "system": "Bot run cost", "sync_kind": "bot_cost", "sync_map": {"fields": {}}},
        token="ana-test",
    )
    old, edge = GS._month(GS._index(NOW) - 4), GS._month(GS._index(NOW) - 2)
    with api.app.state.store.transaction() as c:
        for m in (old, edge):
            at = f"{m}-10T12:00:00Z"
            usage_facts.record_run(
                c, {"id": H.new_id(), "bot": "ops", "task_id": None, "started_at": at}, {"est_cost_usd": 1.5}, at
            )
    first = post(api, f"growth/sources/{src['id']}/sync", {}, token="ana-test")
    assert first["written"] == 2
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE growth_cohorts SET bot_cost=NULL")
        c.execute("DELETE FROM growth_origins")
    later = post(api, f"growth/sources/{src['id']}/sync", {}, token="ana-test")
    assert later["written"] == 1
    rows = {r["month"]: r["bot_cost"] for r in get(api, "growth/cohorts?channel=referrals")["cohorts"]}
    assert rows.get(edge) == 1.5 and rows.get(old) is None


def test_a_bot_cost_run_clears_the_amounts_it_wrote_that_no_longer_apply(api):
    """AC-16: after ownership changes, or a month's cost falls to zero, a month's cost sits on one channel or on
    Unknown, never both."""
    bot(api, "ops")
    bot(api, "cpo")
    post(api, "growth/channels", {"slug": "referrals", "name": "Referrals", "owner_ref": "bot:ops"})
    post(api, "growth/channels", {"slug": "search-ads", "name": "Search", "owner_ref": "bot:cpo"})
    post(api, "growth/channels", {"slug": "events", "name": "Events", "owner_ref": "bot:cpo"})
    src = post(
        api,
        "growth/sources",
        {"truth_for": "bot cost", "system": "Bot run cost", "sync_kind": "bot_cost", "sync_map": {"fields": {}}},
        token="ana-test",
    )
    at = f"{LAST}-10T12:00:00Z"
    with api.app.state.store.transaction() as c:
        for who, usd in (("ops", 4.0), ("cpo", 2.0)):
            usage_facts.record_run(
                c, {"id": H.new_id(), "bot": who, "task_id": None, "started_at": at}, {"est_cost_usd": usd}, at
            )
    sync = lambda: post(api, f"growth/sources/{src['id']}/sync", {}, token="ana-test")  # noqa: E731
    assert sync()["written"] == 2
    assert cohorts(api, "referrals")[0]["bot_cost"] == 4.0 and cohorts(api, "unknown")[0]["bot_cost"] == 2.0

    # ops gets a second channel: its $4.00 moves to Unknown and leaves Referrals.
    post(api, "growth/channels", {"slug": "podcast", "name": "Podcast", "owner_ref": "bot:ops"})
    sync()
    assert cohorts(api, "referrals")[0]["bot_cost"] == 0
    assert cohorts(api, "unknown")[0]["bot_cost"] == 6.0

    # Events is retired: cpo owns one channel again, so its $2.00 moves from Unknown to Search.
    post(api, "growth/channels/events/retire", {})
    sync()
    assert cohorts(api, "search-ads")[0]["bot_cost"] == 2.0 and cohorts(api, "unknown")[0]["bot_cost"] == 4.0

    # Podcast is retired: ops owns one channel again, so its cost goes back to Referrals and Unknown is cleared.
    post(api, "growth/channels/podcast/retire", {})
    sync()
    assert cohorts(api, "referrals")[0]["bot_cost"] == 4.0
    assert cohorts(api, "unknown")[0]["bot_cost"] == 0
    rows = {r["channel"]: r["bot_cost"] for r in get(api, f"growth/cohorts?month={LAST}")["cohorts"]}
    assert sum(v or 0 for v in rows.values()) == 6.0

    # Every cost falls to zero (run cost is append-only, so the run is given no rows): nothing it wrote is left.
    with api.app.state.store.transaction() as c:
        source = c.execute("SELECT * FROM gtm_sources WHERE id=?", (src["id"],)).fetchone()
        result = GS.run(c, H.TICO_ACTOR, dict(source), rows=[])
    assert result["ok"] and result["written"] == 2
    rows = {r["channel"]: r["bot_cost"] for r in get(api, f"growth/cohorts?month={LAST}")["cohorts"]}
    assert sum(v or 0 for v in rows.values()) == 0


MOVE = "20261128182807_growth_source_secrets_to_vault"


def _file_source(api, system, field):
    made = {"truth_for": field, "system": system, "sync_kind": "file", "sync_map": {"fields": {field: "signups"}}}
    return post(api, "growth/sources", made, token="ana-test")


def _vault_rows(api):
    with api.app.state.store.read() as c:
        return {
            r["id"]: r["kind"] for r in c.execute("SELECT id,kind FROM credentials WHERE id LIKE 'growth-source-%'")
        }


def _legacy(api):
    with api.app.state.store.read() as c:
        return {r["source_id"]: r["signing_secret"] for r in c.execute("SELECT * FROM growth_source_secrets")}


def _raw(api):
    path = api.app.state.store.settings.db_path
    return b"".join(p.read_bytes() for p in path.parent.iterdir() if p.name.startswith(path.name))


def test_a_file_sources_signing_secret_is_a_service_row_of_the_vault(api):
    src = setup(api)
    secret = post(api, f"growth/sources/{src['id']}/address", {}, token="ana-test")["signing_secret"]
    assert _vault_rows(api) == {"growth-source-" + src["id"]: "service"} and _legacy(api) == {}
    assert secret.encode() not in _raw(api)
    names = [k["id"] for k in get(api, "credentials")["credentials"]]
    assert "growth-source-" + src["id"] not in names  # never listed, granted or sent to a computer
    body = CSV.encode()
    assert send(api, src["id"], body, sign(secret, body))["ok"]
    listed = next(s for s in get(api, "growth/sources")["sources"] if s["id"] == src["id"])
    assert listed["has_address"] is True


def test_an_address_made_before_the_vault_held_it_works_and_moves_into_the_vault_on_upgrade(api, caplog):
    import sqlite3
    from contextlib import closing

    from backend import migrations

    sealed = setup(api)
    plain, broken = _file_source(api, "Ad sheet", "spend"), _file_source(api, "Kept sheet", "kept_d30")
    store, cipher = api.app.state.store, api.app.state.vault.cipher
    with store.transaction() as c:
        c.executemany(
            "INSERT INTO growth_source_secrets (source_id, signing_secret) VALUES (?,?)",
            [
                (sealed["id"], cipher.seal(c, "growth_sources:" + sealed["id"], "old-sealed")),
                (plain["id"], "old-plain"),  # kept before the secret was sealed
                (broken["id"], cipher.seal(c, "growth_sources:elsewhere", "x")),  # opens under no source's name
            ],
        )
        c.execute("DELETE FROM schema_migrations WHERE version=?", (MOVE,))
    body = CSV.encode()
    assert send(api, sealed["id"], body, sign("old-sealed", body))["ok"]  # read where it is before the upgrade
    caplog.set_level("INFO")
    with closing(sqlite3.connect(store.settings.db_path, isolation_level=None)) as conn:
        migrations.apply(conn)
    assert _vault_rows(api) == {"growth-source-" + s["id"]: "service" for s in (sealed, plain)}
    assert set(_legacy(api)) == {broken["id"]}  # left where it is, named in the log, never its value
    assert f"id=growth_source_secrets:{broken['id']}" in caplog.text and "old-" not in caplog.text
    assert send(api, sealed["id"], body, sign("old-sealed", body))["ok"]
    assert send(api, plain["id"], body, sign("old-plain", body))["ok"]
    has = {s["id"]: s["has_address"] for s in get(api, "growth/sources")["sources"]}
    assert has[sealed["id"]] is has[plain["id"]] is has[broken["id"]] is True
    new = post(api, f"growth/sources/{broken['id']}/address", {}, token="ana-test")["signing_secret"]
    assert _legacy(api) == {} and "growth-source-" + broken["id"] in _vault_rows(api)  # a new address replaces it
    send(api, broken["id"], body, sign(new, body))  # 200: the new signature is taken (its 131 is no share kept)
    send(api, broken["id"], body, sign("x", body), expected=401)


def test_a_credential_already_holding_the_vault_rows_id_keeps_the_old_secret_where_it_is(api, caplog):
    import sqlite3
    from contextlib import closing

    from backend import migrations

    src = setup(api)
    store, cipher = api.app.state.store, api.app.state.vault.cipher
    with store.transaction() as c:
        c.execute(
            "INSERT INTO credentials (id,name,kind,created_at,updated_at,updated_by) VALUES (?,?,?,?,?,?)",
            ("growth-source-" + src["id"], "Someone's key", "api_key", "2026-11-01", "2026-11-01", "human:ana"),
        )
        c.execute(
            "INSERT INTO growth_source_secrets (source_id, signing_secret) VALUES (?,?)",
            (src["id"], cipher.seal(c, "growth_sources:" + src["id"], "old-sealed")),
        )
        c.execute("DELETE FROM schema_migrations WHERE version=?", (MOVE,))
    with closing(sqlite3.connect(store.settings.db_path, isolation_level=None)) as conn:
        migrations.apply(conn)
    assert set(_legacy(api)) == {src["id"]}  # the vault wrote nothing, so the only copy stays
    assert _vault_rows(api) == {"growth-source-" + src["id"]: "api_key"}
    assert f"id=growth_source_secrets:{src['id']}" in caplog.text
    body = CSV.encode()
    assert send(api, src["id"], body, sign("old-sealed", body))["ok"]
    post(api, f"growth/sources/{src['id']}/address", {}, token="ana-test", expected=409)
    assert set(_legacy(api)) == {src["id"]}  # a refused new address keeps the old one working
    assert send(api, src["id"], body, sign("old-sealed", body))["ok"]


def test_a_signing_secret_the_vault_cannot_open_at_the_upgrade_moves_at_a_later_start(tmp_path, monkeypatch, caplog):
    import importlib
    import sqlite3
    from contextlib import closing

    from backend import app as app_module
    from backend import migrations
    from backend.config import Settings
    from backend.credentials import CredentialCipher
    from backend.store import Store
    from backend.tests.helpers.credentials import FakeKMS

    class Down:
        def decrypt(self, **kwargs):
            raise RuntimeError("KMS unreachable")

    kms, reach = FakeKMS(), {"kms": None}
    monkeypatch.setenv("TICO_CREDENTIAL_KMS_KEY", "test-key")
    monkeypatch.setattr("boto3.client", lambda name, *a, **k: reach["kms"] if name == "kms" else pytest.fail(name))
    store = Store(Settings(db_path=tmp_path / "hub.db", company_name="Acme"))
    store.initialize()
    with store.transaction() as c:
        stored = CredentialCipher("test-key", kms).seal(c, "growth_sources:src1", "kept-before")
        c.execute("INSERT INTO growth_source_secrets (source_id, signing_secret) VALUES ('src1', ?)", (stored,))
        # Kept before sealing: it reads without the vault, but keeping it in the vault needs the key.
        c.execute("INSERT INTO growth_source_secrets (source_id, signing_secret) VALUES ('src2', 'plain-before')")
        c.execute("DELETE FROM schema_migrations WHERE version=?", (MOVE,))
    reach["kms"] = Down()
    caplog.set_level("INFO")
    with closing(sqlite3.connect(store.settings.db_path, isolation_level=None)) as conn:
        migrations.apply(conn)  # the start does not fail
    assert "category=vault_unavailable id=growth_source_secrets:src1" in caplog.text
    assert "category=vault_unavailable id=growth_source_secrets:src2" in caplog.text
    move = importlib.import_module("backend.migrations." + MOVE)
    with store.read() as c:
        assert move.left(c)
    assert move.settle(store, CredentialCipher("test-key", Down())) == 0  # still down: left again
    reach["kms"] = kms
    app_module._vault_start(store, CredentialCipher("test-key", kms))  # KMS is back: the next start moves it
    with store.read() as c:
        assert not move.left(c)
        assert GS.open_secret(c, CredentialCipher("test-key", kms), "src1") == "kept-before"
        assert GS.open_secret(c, CredentialCipher("test-key", kms), "src2") == "plain-before"
    assert "kept-before" not in caplog.text and "plain-before" not in caplog.text
