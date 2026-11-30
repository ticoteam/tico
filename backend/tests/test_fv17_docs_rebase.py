"""FV-17 bug 2: a section or append write sent on an older version lands on the newer one only when it writes the body
and nothing else, to a live doc, from a version that really is older (formal/DocsOptimisticLockAndSync.tla)."""

from backend.tests.helpers.docs import ANA, CARA, call, make

GUIDE = "# Usage\nRun it.\n# FAQ\nAsk Ben.\n"


def patch(doc_id, version, who=ANA, expected=200, **fields):
    return lambda api: call(api, "PATCH", "docs/" + doc_id, {"version": version, **fields}, who, expected)


def newer(api):
    """A guide Cara changed after Ana read version 1: version 2, FAQ changed, title and path as made."""
    doc = make(api, "Guide", GUIDE, who=CARA, path="ops/guide.md")
    patch(doc["id"], 1, who=CARA, body=GUIDE.replace("Ask Ben.", "Ask Cara."))(api)
    return doc["id"]


def current(api, doc_id):
    return call(api, "GET", "docs/" + doc_id)["doc"]


def test_a_stale_append_still_lands_when_it_only_writes_the_body(api):
    doc_id = newer(api)
    landed = patch(doc_id, 1, body="More.", append=True)(api)["doc"]
    assert landed["version"] == 3 and "Ask Cara." in landed["body"] and landed["body"].endswith("More.\n")


def test_a_stale_partial_write_that_also_renames_moves_archives_or_locks_is_refused(api):
    doc_id = newer(api)
    for extra in ({"title": "Renamed"}, {"path": "elsewhere/guide.md"}, {"archived": True}, {"locked": True}):
        refused = patch(doc_id, 1, expected=409, body="More.", append=True, **extra)(api)
        assert refused["error"]["code"] == "version_conflict" and refused["error"]["version"] == 2, extra
        section = patch(doc_id, 1, expected=409, body="Run twice.", section="Usage", **extra)(api)
        assert section["error"]["code"] == "version_conflict", extra
    after = current(api, doc_id)
    assert (after["version"], after["title"], after["path"], after["archived"]) == (2, "Guide", "ops/guide.md", False)
    assert after["locked"] is False and "More." not in after["body"] and "Run it." in after["body"]


def test_a_stale_partial_write_to_an_archived_doc_is_refused(api):
    doc_id = newer(api)
    archived = patch(doc_id, 2, archived=True)(api)["doc"]
    assert archived["version"] == 3 and archived["archived"] is True
    refused = patch(doc_id, 2, expected=409, body="More.", append=True)(api)
    assert refused["error"]["code"] == "version_conflict" and refused["error"]["version"] == 3
    after = current(api, doc_id)
    assert after["version"] == 3 and after["archived"] is True and "More." not in after["body"]


def test_a_partial_write_from_a_version_that_does_not_exist_yet_is_refused(api):
    doc_id = newer(api)
    for version in (3, 99):
        refused = patch(doc_id, version, expected=409, body="More.", append=True)(api)
        assert refused["error"]["code"] == "version_conflict" and refused["error"]["version"] == 2
    assert current(api, doc_id)["version"] == 2
