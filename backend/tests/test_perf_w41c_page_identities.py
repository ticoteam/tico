"""The whole page identity map reads each page's versions once and no other file's, and names the same pages as the
lookup of a few identities. Synthetic rows only."""

from types import MappingProxyType

import pytest

from backend import files

NOW = "2026-01-01T00:00:00Z"


def digest(n):
    return f"{n:064x}"


def add_file(c, fid, *versions, bot="ops", state="ready", page=True):
    """A file and its versions, each (blob, poster, thumb, digest, source digest)."""
    c.execute(
        "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,state,first_activity_at,"
        "last_activity_at) VALUES(?,?,'bot',?,'Synthetic','page','text/html',?,?,?,?)",
        (fid, bot, f"{fid}.html", f"{fid}.html", state, NOW, NOW),
    )
    if page:
        c.execute("INSERT INTO pages(file_id,created_at,updated_at) VALUES(?,?,?)", (fid, NOW, NOW))
    for number, (blob, poster, thumb, own, source) in enumerate(versions, 1):
        for bid in {blob, poster, thumb} - {None}:
            c.execute(
                "INSERT OR IGNORE INTO blobs(id,owner,digest,size,name,content_type,created_at) "
                "VALUES(?,'bot:ops',?,1,'page.html','text/html',?)",
                (bid, f"{bid}-bytes", NOW),
            )
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,poster_blob_id,thumb_blob_id,digest,source_digest,"
            "size,name,mime,actor,created_at) VALUES(?,?,?,?,?,?,?,1,'page.html','text/html','bot:ops',?)",
            (fid, number, blob, poster, thumb, own, source, NOW),
        )


def alias(c, identity, fid):
    c.execute("INSERT INTO page_identities(identity,file_id) VALUES(?,?)", (identity, fid))


def named(found):
    return {identity: set(ids) for identity, ids in found.items() if ids}


def measured(c, call):
    """(the statements `call` ran, the virtual machine steps they took)"""
    seen, steps = [], [0]

    def step():
        steps[0] += 1

    c.set_trace_callback(seen.append)
    c.set_progress_handler(step, 1)
    try:
        call()
    finally:
        c.set_progress_handler(None, 0)
        c.set_trace_callback(None)
    return seen, steps[0]


# What `company` below makes: every identity, and the pages it names.
EXPECTED = {
    "live": {"live"},
    "blob-1": {"live"},
    "poster-1": {"live"},
    "thumb-1": {"live"},
    digest(1): {"live", "twin"},
    digest(2): {"live"},
    "blob-2": {"live"},
    digest(3): {"live"},
    "purged": {"live", "twin"},
    "twin": {"twin"},
    "blob-twin": {"twin"},
    "gone": {"gone"},
    "blob-gone": {"gone"},
    "elsewhere": {"elsewhere"},
    "blob-elsewhere": {"elsewhere"},
    digest(4): {"elsewhere"},  # not `gone`: a live file of its own bot has these bytes
    digest(6): {"elsewhere"},
}


@pytest.fixture
def company(api):
    store = api.app.state.store
    with store.transaction() as c:
        add_file(
            c,
            "live",
            ("blob-1", "poster-1", "thumb-1", digest(1), digest(2)),
            ("blob-2", None, None, digest(3), None),
            ("", "", "", "", ""),
        )
        add_file(c, "twin", ("blob-twin", None, None, digest(1), None))
        add_file(c, "gone", ("blob-gone", None, None, digest(4), digest(5)), state="deleted")
        add_file(c, "elsewhere", ("blob-elsewhere", None, None, digest(4), digest(6)), bot="finance", state="deleted")
        add_file(c, "note", ("blob-note", "poster-note", "thumb-note", digest(4), digest(7)), page=False)
        add_file(c, "export", ("blob-export", None, None, digest(8), digest(5)), page=False)
        alias(c, "purged", "live")
        alias(c, "purged", "twin")
        alias(c, "", "twin")
    return store


def test_the_whole_map_names_every_page_by_every_identity(company):
    with company.read_transaction() as c:
        found = files._identities(c)
    assert named(found) == EXPECTED
    assert "" not in found and None not in found


def test_a_page_with_an_empty_id_is_named_only_by_its_versions(api):
    with api.app.state.store.transaction() as c:
        add_file(c, "", ("blob-1", None, None, digest(1), None))
        assert named(files._identities(c)) == {"blob-1": {""}, digest(1): {""}}


def test_looking_up_identities_answers_as_the_whole_map(company):
    with company.read_transaction() as c:
        whole = named(files._identities(c))
        asked = [*whole, "note", "blob-note", digest(5), digest(8), "absent"]
        assert named(files._identities(c, asked)) == whole
        for identity in asked:
            assert named(files._identities(c, [identity])) == {k: v for k, v in whole.items() if k == identity}


def test_the_shared_map_is_read_only_and_the_same(company):
    with company.read_transaction() as c:
        shared = files.all_page_identities(c)
    assert isinstance(shared, MappingProxyType)
    assert shared == {identity: frozenset(ids) for identity, ids in EXPECTED.items()}
    assert all(isinstance(ids, frozenset) for ids in shared.values())


def test_the_whole_map_reads_page_versions_once_and_no_other_files(api):
    with api.app.state.store.transaction() as c:
        for n in range(5):
            add_file(c, f"page-{n}", (f"blob-{n}", f"poster-{n}", f"thumb-{n}", digest(n), digest(100 + n)))
        seen, few = measured(c, lambda: files._identities(c))
        assert sum(s.count("bot_file_versions") for s in seen) == 1, seen
        for n in range(200):
            add_file(c, f"plain-{n}", (f"other-{n}", None, None, digest(1000 + n), digest(2000 + n)), page=False)
        _, many = measured(c, lambda: files._identities(c))
    assert many < 1.5 * few, (few, many)


def test_a_missing_page_identities_table_returns_empty(company):
    with company.transaction() as c:
        c.execute("DROP TABLE page_identities")
        assert files._identities(c) == {}
        assert files._identities(c, ["live"]) == {"live": set()}
