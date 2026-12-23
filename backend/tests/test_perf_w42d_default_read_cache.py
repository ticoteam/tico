"""Wave 42D: snapshot-cache default_read._explicit, candidates, _shared, tools owner, and reads."""

from backend import default_read
from backend.store import H

AT = "2026-12-01T10:00:00Z"


def _trace(c, fn):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        return fn(), seen
    finally:
        c.set_trace_callback(None)


def _seed(api):
    store = api.app.state.store
    with store.transaction() as c:
        for i in range(6):
            bot = f"bot{i}"
            c.execute(
                "INSERT OR IGNORE INTO bots(id,slug,state,created_at) VALUES(?,?,'active',?)",
                (bot, bot, AT),
            )
        # 6 default-read API tools + 2 sharing the same env ("SHARED_KEY") for choices().
        for i in range(6):
            tid = f"t{i}"
            c.execute(
                "INSERT INTO tools(id,name,base_url,delivery,kind,everyone_reads,created_by,created_at,updated_at) "
                "VALUES(?,?,?, 'proxy','api',1,'human:ana',?,?)",
                (tid, f"Tool {i}", f"https://api{i}.example", AT, AT),
            )
            c.execute(
                "INSERT INTO credentials(id,name,env,kind,access_level,tool_id,ciphertext,created_by,updated_by,"
                "created_at,updated_at) VALUES(?,?,?,'api_key','read',?,X'01','human:ana','human:ana',?,?)",
                (f"k{i}", f"Key {i}", f"KEY_{i}", tid, AT, AT),
            )
        for j in range(2):
            tid = f"sh{j}"
            c.execute(
                "INSERT INTO tools(id,name,base_url,delivery,kind,everyone_reads,created_by,created_at,updated_at) "
                "VALUES(?,?,?, 'proxy','api',1,'human:ana',?,?)",
                (tid, f"Shared {j}", f"https://sh{j}.example", AT, AT),
            )
            c.execute(
                "INSERT INTO credentials(id,name,env,kind,access_level,tool_id,ciphertext,created_by,updated_by,"
                "created_at,updated_at) VALUES(?,?,'SHARED_KEY','api_key','read',?,X'01','human:ana','human:ana',?,?)",
                (f"shk{j}", f"Shared Key {j}", tid, AT, AT),
            )
        # An un-encrypted credential (ciphertext IS NULL) and a loose credential (no tool_id).
        c.execute(
            "INSERT INTO credentials(id,name,env,kind,access_level,tool_id,ciphertext,created_by,updated_by,"
            "created_at,updated_at) VALUES('k-empty','Empty','EMPTY_KEY','api_key','read','t0',NULL,'human:ana','human:ana',?,?)",
            (AT, AT),
        )
        c.execute(
            "INSERT INTO credentials(id,name,env,kind,access_level,tool_id,ciphertext,created_by,updated_by,"
            "created_at,updated_at) VALUES('k-loose','Loose','KEY_1','api_key','read',NULL,X'01','human:ana','human:ana',?,?)",
            (AT, AT),
        )
        # Give each bot an explicit grant so _explicit runs non-empty.
        for i in range(6):
            c.execute(
                "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at) VALUES(?,?,?,'human:ana',?)",
                (f"g{i}", f"k{i}", f"bot:bot{i}", AT),
            )
    return store


def test_default_read_snapshot_reads_stored_credentials_and_owner_once(api):
    store = _seed(api)
    bots = [f"bot:bot{i}" for i in range(6)]
    tools = [f"t{i}" for i in range(6)]

    # Baseline outside a snapshot: exact answers for every bot & tool.
    expected_reads = {}
    expected_keys = {}
    expected_choices = {}
    with store.read() as c:
        for i, bot in enumerate(bots):
            explicit = frozenset({f"k{i}", "k-empty", "k-loose", "k-missing"})
            expected_reads[bot] = default_read.reads(c, bot, explicit)
            expected_choices[bot] = default_read.choices(c, bot, explicit)
            for tid in tools:
                expected_keys[(bot, tid)] = default_read.keys_of(c, tid, bot)
        # Empty explicit + non-bot + archived bot outside snapshot.
        assert default_read._explicit(c, frozenset()) == (set(), set())
        assert default_read.reads(c, "human:ana", frozenset()) == {}

    # Inside one read_transaction snapshot: 6 bots x 6 tools -> 1 STORED_KEYS_SQL, 1 CANDIDATES_SQL, 1 tools-owner lookup.
    with store.read_transaction() as c:
        default_read.prime_readers(c, bots)

        def work():
            for i, bot in enumerate(bots):
                explicit = frozenset({f"k{i}", "k-empty", "k-loose", "k-missing"})
                got = default_read.reads(c, bot, explicit)
                assert got == expected_reads[bot]
                # Mutating caller's returned dict must not corrupt snapshot cache.
                got["injected"] = "bad"
                assert default_read.reads(c, bot, explicit) == expected_reads[bot]
                # Non-frozenset caller still hits cache cleanly.
                assert default_read.reads(c, bot, set(explicit)) == expected_reads[bot]
                assert default_read.choices(c, bot, explicit) == expected_choices[bot]
                for tid in tools:
                    assert default_read.keys_of(c, tid, bot) == expected_keys[(bot, tid)]
            assert default_read.reads(c, "human:ana", frozenset()) == {}
            assert default_read.reads(c, "bot:nonexistent", frozenset()) == {}

        _, seen = _trace(c, work)
        stored_qs = [s for s in seen if "SELECT id, tool_id, env FROM credentials" in s]
        explicit_in_qs = [s for s in seen if "SELECT tool_id, env FROM credentials WHERE id IN" in s]
        cand_qs = [s for s in seen if "FROM tools t JOIN credentials k" in s]
        owner_qs = [s for s in seen if "page_owners" in s or "registry_metadata" in s]
        assert len(stored_qs) == 1, stored_qs
        assert explicit_in_qs == [], explicit_in_qs
        assert len(cand_qs) == 1, cand_qs
        assert len(owner_qs) <= 2, owner_qs


def test_default_read_snapshot_handles_no_candidates_and_empty_explicit(api):
    store = api.app.state.store
    with store.transaction() as c:
        c.execute(
            "INSERT OR IGNORE INTO bots(id,slug,state,created_at) VALUES('solo','solo','active',?)",
            (AT,),
        )
    with store.read_transaction() as c:
        assert default_read.reads(c, "bot:solo", frozenset()) == {}
        assert default_read.reads(c, "bot:solo", frozenset()) == {}
        assert default_read._explicit(c, frozenset()) == (set(), set())
    assert H.is_bot("bot:solo")
