"""Pages, Library › Files, file search and hard delete (docs/pages.md, docs/files.md). Visibility first: a page or
file the reader may not read leaves no title, count or text anywhere.

Also here: the page kit (a published version keeps the kit it was published with), page history (the pages a person
opened, theirs alone, and `tico_page_history` reading them as the person), the Goals card (the Goals page's owner bot
proposes goals as one card in the person's chat; nothing is made until the person confirms, and only the rows they
kept, as them), and publishing and document-link edits that keep page versions and reconcile task approvals."""

import base64
import hashlib
import json
import sqlite3

import pytest
import time_machine
from contextlib import closing
from datetime import datetime, timedelta, timezone

from backend import blobs as B, file_library, page_history, pages as P
from backend import task_engine as E
from backend import task_pages
from backend import task_requirements as R
from backend import visuals as V
from backend.store import H, encode
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import assign, claim, get, headers, post, put, ready, runner, setup_attempt  # noqa: F401  (fixtures)
from backend.tests.helpers.assistant import assistant_turn
from backend.tests.helpers.chat_goals import setup
from backend.tests.helpers.company import bot
from backend.tests.helpers.groups import send
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.mcp import call
from backend.tests.helpers.openapi_v2 import conforms
from backend.tests.helpers.page_requirement import _say
from backend.tests.helpers.pages import HTML, page, read
from backend.tests.helpers.visuals import VISUALS


def test_a_published_page_is_stored_as_written_and_reads_with_its_status_fields_only_for_whoever_may_see_it(api):
    _, attempt = turn(api)  # ben's chat with ops
    made = page(api, attempt, title="Engineering weekly", cadence="weekly", as_of="2026-10-27")
    assert made.status_code == 200, made.text
    body = made.json()
    fid = body["page"]["file_id"]
    assert body["unembedded"] == []
    assert api.get("/api/v2/files/" + fid, headers=headers("ben-test")).content == HTML
    seen = read(api, fid, "ben-test").json()["page"]
    assert set(seen) >= {
        "file_id",
        "title",
        "bot_id",
        "bot_name",
        "version",
        "updated_at",
        "updated_by",
        "cadence",
        "as_of",
        "stale_days",
        "replaced_by_id",
        "archived",
        "task_id",
        "src",
    }
    assert (seen["title"], seen["cadence"], seen["as_of"], seen["version"]) == (
        "Engineering weekly",
        "weekly",
        "2026-10-27",
        1,
    )
    assert seen["updated_by"] == "bot:ops" and seen["stale_days"] is None
    assert seen["src"] is None  # no visual address: an Open card
    for other in ("cara-test", "ana-test"):
        assert read(api, fid, other).status_code == 404
        many = api.get("/api/v2/pages", params={"ids": fid}, headers=headers(other)).json()
        assert many == {"pages": []}
        assert "Engineering" not in api.get("/api/v2/pages", headers=headers(other)).text
    # The same bytes again are no new version; a change is.
    assert page(api, attempt).json()["page"]["version"] == 1
    assert page(api, attempt, data=HTML.replace(b"42", b"43")).json()["page"]["version"] == 2
    assert read(api, fid, "ben-test").json()["page"]["title"] == "Engineering weekly"  # named: its <title> never wins


def test_a_page_stored_cleaned_before_is_stored_as_written_when_published_again_unchanged(api):
    """Pages were once cleaned when published (their scripts removed): the version kept the original's digest as its
    source. The same source published again now stores the page as written, so it runs; again after that is no change."""
    _, attempt = turn(api)
    fid = page(api, attempt).json()["page"]["file_id"]
    # A version as an old publish stored it: cleaned bytes, with the source's digest beside them.
    with api.app.state.store.transaction() as c:
        old = dict(c.execute("SELECT * FROM bot_file_versions WHERE file_id=? AND version=1", (fid,)).fetchone())
        old |= {"version": 2, "digest": "0" * 64, "source_digest": hashlib.sha256(HTML).hexdigest()}
        c.execute(
            f"INSERT INTO bot_file_versions({','.join(old)}) VALUES({','.join('?' * len(old))})", tuple(old.values())
        )
        c.execute("UPDATE bot_files SET current_version=2 WHERE id=?", (fid,))
    again = page(api, attempt).json()["page"]
    assert again["version"] == 3
    assert api.get("/api/v2/files/" + fid, headers=headers("ben-test")).content == HTML
    assert page(api, attempt).json()["page"]["version"] == 3


def test_a_page_has_an_inline_address_only_with_a_visual_address(api):
    _, attempt = turn(api)
    fid = page(api, attempt).json()["page"]["file_id"]
    api.app.state.store.settings.visual_origin = "https://visuals.acme.example"
    try:
        src = read(api, fid, "ben-test").json()["page"]["src"]
    finally:
        api.app.state.store.settings.visual_origin = ""
    assert src.startswith("https://visuals.acme.example/visuals/")


def test_publishing_refuses_what_is_not_a_page(api):
    _, attempt = turn(api)
    assert page(api, attempt, name="notes.md").status_code == 422
    assert page(api, attempt, cadence="hourly").status_code == 422
    assert page(api, attempt, as_of="last week").status_code == 422
    assert (
        api.post("/api/v2/pages", params={"name": "x.html"}, content=HTML, headers=headers("ben-test")).status_code
        == 200
    )  # a person publishes under their Assistant storage bot


def test_an_untitled_page_takes_its_newest_versions_heading_and_a_given_or_renamed_title_stands(api):
    """Published with no --title, a page is named by each version's own <title>, else its first <h1>, never its file
    name, and the publish answers with that title; a title given at publish or a rename is never overwritten."""
    _, attempt = turn(api)
    made = page(api, attempt, name="draft.html").json()
    fid = made["page"]["file_id"]
    assert made["file"]["title"] == made["page"]["title"] == "Weekly"
    newer = page(api, attempt, name="draft.html", data=HTML.replace(b"<title>Weekly", b"<title>Weekly, week 2")).json()
    assert newer["file"]["title"] == read(api, fid, "ben-test").json()["page"]["title"] == "Weekly, week 2"
    headed = page(api, attempt, name="headed.html", data=b"<h1>Acme <b>review</b></h1><p>Up 4%.</p>").json()
    assert headed["page"]["title"] == "Acme review"
    assert api.patch("/api/v2/files/" + fid, json={"title": "Numbers"}, headers=headers("ben-test")).status_code == 200
    page(api, attempt, name="draft.html", data=HTML.replace(b"<title>Weekly", b"<title>Weekly, week 3"))
    assert read(api, fid, "ben-test").json()["page"]["title"] == "Numbers"


def test_a_page_goes_stale_after_one_and_a_half_cadences():
    now = datetime(2026, 10, 28, tzinfo=timezone.utc)
    stamp = lambda days: (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    assert P.stale_days(stamp(10), "weekly", now) is None
    assert P.stale_days(stamp(11), "weekly", now) == 11
    assert P.stale_days(stamp(2), "daily", now) == 2
    assert P.stale_days(stamp(400), "none", now) is None


def test_a_replaced_page_names_its_replacement_only_to_readers_who_may_see_it(api):
    _, attempt = turn(api)
    old = page(api, attempt).json()["page"]["file_id"]
    new = page(api, attempt, name="weekly-2.html", data=HTML + b"<p>v2</p>", replaces=old).json()["page"]
    seen = read(api, old, "ben-test").json()["page"]
    assert (seen["replaced_by_id"], seen["replaced_by_title"]) == (new["file_id"], "Weekly")  # its own <title>
    # A bot without write rights on the old page cannot replace it.
    _, other = turn(api, bot="finance")
    assert page(api, other, name="f.html", replaces=old).status_code == 404


def test_a_page_filed_on_a_task_lists_on_it_once_and_is_pinned_nowhere(api):
    _, attempt = turn(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Q3 launch", "body": "x", "private": True}, token="ben-test")
    made = page(api, attempt, name="launch.html", task=task["id"])
    assert made.status_code == 200, made.text
    fid = made.json()["page"]["file_id"]
    page(api, attempt, name="launch.html", task=task["id"], data=HTML + b"<p>v2</p>")  # a new version: one pin
    listed = api.get("/api/v2/pages?task=" + task["id"], headers=headers("ben-test")).json()["pages"]
    assert [p["file_id"] for p in listed] == [fid]
    shown = read(api, fid, "ben-test").json()
    assert shown["page"]["version"] == 2 and shown["pinned"] == []
    assert read(api, fid, "cara-test").status_code == 404  # a private task's page


def test_archiving_hides_a_page_from_lists_and_search_until_its_bot_publishes_a_change(api):
    _, attempt = turn(api)
    fid = page(api, attempt).json()["page"]["file_id"]
    assert api.patch("/api/v2/pages/" + fid, json={"archived": True}, headers=headers("cara-test")).status_code == 404
    done = api.patch("/api/v2/pages/" + fid, json={"archived": True}, headers=headers(attempt["token"]))
    assert done.status_code == 200 and done.json()["page"]["archived"] is True
    assert api.get("/api/v2/pages", headers=headers("ben-test")).json()["pages"] == []
    assert [
        p["file_id"] for p in api.get("/api/v2/pages?archived=true", headers=headers("ben-test")).json()["pages"]
    ] == [fid]
    assert read(api, fid, "ben-test").status_code == 200  # still opens from a link
    assert api.get("/api/v2/files/search?q=pipeline", headers=headers("ben-test")).json()["results"] == []
    page(api, attempt, data=HTML + b"<p>new</p>")
    assert [p["file_id"] for p in api.get("/api/v2/pages", headers=headers("ben-test")).json()["pages"]] == [fid]


def test_library_lists_only_what_each_person_may_see_without_totals_and_pages_on(api):
    _, attempt = turn(api)
    for i in range(5):
        assert publish(api, attempt, name=f"note-{i}.md", text=f"# Note {i}").status_code == 200
    page(api, attempt)
    first = api.get("/api/v2/files?limit=4", headers=headers("ben-test")).json()
    assert "total" not in first and len(first["files"]) == 4 and first["has_more"]
    rest = api.get(
        "/api/v2/files", params={"limit": 4, "cursor": first["next_cursor"]}, headers=headers("ben-test")
    ).json()
    ids = [f["id"] for f in first["files"] + rest["files"]]
    assert len(ids) == len(set(ids)) == 6 and not rest["has_more"]
    pages_only = api.get("/api/v2/files?kind=page", headers=headers("ben-test")).json()["files"]
    assert [f["library_kind"] for f in pages_only] == ["page"]
    docs = api.get("/api/v2/files?kind=document", headers=headers("ben-test")).json()["files"]
    assert len(docs) == 5
    for other in ("cara-test", "ana-test"):
        seen = api.get("/api/v2/files", headers=headers(other))
        assert seen.json() == {"files": [], "has_more": False, "next_cursor": None}
    assert api.get("/api/v2/files?kind=everything", headers=headers("ben-test")).status_code == 422


def test_a_teams_files_are_its_bots_and_the_files_on_its_tasks(api):
    send(api, "POST", "groups", {"name": "Product", "add": {"people": ["cara"], "bots": ["cpo"]}})
    gid = next(g["id"] for g in get(api, "groups"))
    machine, attempt = turn(api)  # ops is on no team
    with api.app.state.store.transaction() as c:
        tid = H.task_create(c, "human:ana", "Pricing", "Details.", "human:cara", lint=False)["id"]
    on_task = publish(api, attempt, name="pricing.md", text="# Pricing", task=tid).json()["file"]["id"]
    publish(api, attempt, name="ops.md", text="# Ops")
    _, cpo = turn(api, bot="cpo", machine=machine)
    own = publish(api, cpo, name="roadmap.md", text="# Roadmap").json()["file"]["id"]
    listed = api.get("/api/v2/files", params={"team": gid}, headers=headers("ben-test")).json()["files"]
    assert sorted(f["id"] for f in listed) == sorted([on_task, own])
    assert api.get("/api/v2/files?team=nowhere", headers=headers("ben-test")).status_code == 404


def test_search_finds_text_and_titles_ranks_titles_first_and_never_shows_another_persons_file(api):
    _, attempt = turn(api)
    publish(api, attempt, name="pricing.md", text="# Pricing\nThe enterprise plan costs more.")
    publish(api, attempt, name="notes.md", text="We talked about pricing for the launch.")
    publish(api, attempt, name="pipeline.csv", text="account,stage,amount\nAcme,won,100\n")
    page(api, attempt)
    hits = api.get("/api/v2/files/search?q=pricing", headers=headers("ben-test")).json()["results"]
    assert [h["title"] for h in hits][:2] == ["pricing.md", "notes.md"]
    assert hits[1]["excerpt"].startswith("We talked about pricing")
    assert [
        h["title"] for h in api.get("/api/v2/files/search?q=stage", headers=headers("ben-test")).json()["results"]
    ] == ["pipeline.csv"]
    assert [
        h["page"] for h in api.get("/api/v2/files/search?q=deals", headers=headers("ben-test")).json()["results"]
    ] == [True]
    # A page's script is not its text.
    assert api.get("/api/v2/files/search?q=alert", headers=headers("ben-test")).json()["results"] == []
    for other in ("cara-test", "ana-test"):
        assert api.get("/api/v2/files/search?q=pricing", headers=headers(other)).json() == {"results": []}


def test_the_background_pass_indexes_older_files_and_lists_task_attachments(api):
    _, attempt = turn(api)
    fid = publish(api, attempt, name="old.md", text="An archived quarterly forecast").json()["file"]["id"]
    store = api.app.state.store
    with store.transaction() as c:
        file_library.unindex(c, fid)
    assert api.get("/api/v2/files/search?q=forecast", headers=headers("ben-test")).json()["results"] == []
    task = post(
        api,
        "tasks",
        {"owner": "bot:ops", "title": "Review the budget", "body": "Check Q3", "private": True},
        "ben-test",
    )
    digest = api.app.state.blobs.put(b"quarter,total\nQ3,9\n", "text/csv")
    with store.transaction() as c:
        from backend.blobs import register
        from backend.auth import Identity

        item = register(c, Identity("human:ben", "human"), digest, 19, "budget.csv", "text/csv")
        c.execute("INSERT INTO task_assets VALUES(?,?)", (task["id"], item["id"]))
    assert file_library.backfill(store, api.app.state.blobs) >= 2
    assert [
        h["id"] for h in api.get("/api/v2/files/search?q=forecast", headers=headers("ben-test")).json()["results"]
    ] == [fid]
    listed = api.get("/api/v2/files?task=" + task["id"], headers=headers("ben-test")).json()["files"]
    assert [f["title"] for f in listed] == ["budget.csv"]
    assert api.get("/api/v2/files?task=" + task["id"], headers=headers("cara-test")).json()["files"] == []


def test_hard_delete_is_the_owners_removes_the_bytes_and_keeps_only_that_it_happened(api):
    _, attempt = turn(api, who="ana-test")  # ana's chat: the owner sees its files
    gone = publish(api, attempt, name="leak.md", text="secret plan v1").json()["file"]["id"]
    publish(api, attempt, name="leak.md", text="secret plan v2")
    kept = publish(api, attempt, name="copy.md", text="secret plan v2").json()["file"]["id"]  # the same bytes
    blobs = api.app.state.blobs
    with api.app.state.store.read() as c:
        digests = {r[0] for r in c.execute("SELECT digest FROM bot_file_versions WHERE file_id=?", (gone,))}
    assert len(digests) == 2
    for who in ("ben-test", attempt["token"]):
        assert api.delete("/api/v2/files/" + gone, headers=headers(who)).status_code == 403
    aged(api)
    done = api.delete("/api/v2/files/" + gone, headers=headers("ana-test"))
    assert done.status_code == 200 and done.json() == {"deleted": gone, "versions": 2}
    still = {d for d in digests if (blobs.directory / blobs.key(d)).is_file()}
    assert still == {hashlib.sha256(b"secret plan v2").hexdigest()}  # v1's bytes are gone, the shared ones stay
    assert api.get("/api/v2/files/" + kept, headers=headers("ana-test")).content == b"secret plan v2"
    for path in ("", "/versions/1"):
        assert api.get("/api/v2/files/" + gone + path, headers=headers("ana-test")).status_code == 404
    assert api.get("/api/v2/files/" + gone + "/versions", headers=headers("ana-test")).json()["versions"] == []
    log = api.get("/api/v2/files/" + gone + "/activity", headers=headers("ana-test")).json()["activity"]
    assert log[0]["action"] == "deleted" and log[0]["digest"] is None
    listed = api.get("/api/v2/files", headers=headers("ana-test")).text
    search = api.get("/api/v2/files/search?q=secret", headers=headers("ana-test")).json()["results"]
    assert gone not in listed and [h["id"] for h in search] == [kept]
    assert api.delete("/api/v2/files/" + gone, headers=headers("ana-test")).status_code == 404
    # The same path published again is a new file, not the deleted one.
    again = publish(api, attempt, name="leak.md", text="clean").json()["file"]["id"]
    assert again != gone


def aged(api):
    """Minutes later: nothing was written just now (blobs.FRESH_SECONDS)."""
    api.app.state.blobs._fresh.clear()


def on_disk(api, data):
    blobs = api.app.state.blobs
    return (blobs.directory / blobs.key(hashlib.sha256(data).hexdigest())).is_file()


ICON_SIZE = 16


def icon_png(api):
    from backend.tests.helpers.team_icon import image

    assert api.post("/api/v2/team/icon", content=image(), headers=headers()).status_code == 200
    return api.get("/api/v2/team/icon").content


# Every place that keeps bytes adds a `blobs` row of its own, so a digest another row names outlives a file's hard
# delete; the team icon's retired digest is the one reference without a row (file_library.still_used reads it).
def share_another_file(api, attempt, data):
    kept = publish(api, attempt, name="copy.txt", text=None, content_base64=base64.b64encode(data).decode()).json()[
        "file"
    ]["id"]
    return lambda: api.get("/api/v2/files/" + kept, headers=headers("ana-test")).content == data


def share_task_file(api, attempt, data):
    tid = post(api, "tasks", {"owner": "ops", "title": "Report", "body": "x"})["id"]
    made = post(api, f"tasks/{tid}/files", {"name": "report.txt", "text": data.decode()})
    return lambda: api.get(f"/api/v2/files/{made['file_id']}", headers=headers("ana-test")).content == data


def share_registered_blob(api, attempt, data):
    from types import SimpleNamespace

    with api.app.state.store.transaction() as c:
        digest = api.app.state.blobs.put(data, "text/plain")
        bid = B.register(c, SimpleNamespace(actor="seed"), digest, len(data), "note.txt", "text/plain")["id"]
    return lambda: api.app.state.blobs.get(hashlib.sha256(data).hexdigest()) == data and bid


def share_meeting_media(api, attempt, data):
    # A meeting's recording, a person's chat upload or a message attachment: each writer registers its own row.
    from types import SimpleNamespace

    with api.app.state.store.transaction() as c:
        B.register(
            c,
            SimpleNamespace(actor="human:ana"),
            hashlib.sha256(data).hexdigest(),
            len(data),
            "audio.webm",
            "audio/webm",
        )
    return lambda: on_disk(api, data)


def share_team_icon(api, attempt, data):
    return lambda: api.get("/api/v2/team/icon").content == data


def share_retired_icon(api, attempt, data):
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key,value) VALUES('team_icon',?)",
            (json.dumps({"id": "gone", "digest": "0" * 64, "retired_digest": hashlib.sha256(data).hexdigest()}),),
        )
    return lambda: on_disk(api, data)


def test_bytes_another_kind_of_row_still_names_survive_a_hard_delete(api):
    _, attempt = turn(api, who="ana-test")
    for share in [
        share_another_file,
        share_task_file,
        share_registered_blob,
        share_meeting_media,
        share_team_icon,
        share_retired_icon,
    ]:
        data = icon_png(api) if share is share_team_icon else b"Acme shared bytes " + share.__name__.encode()
        gone = publish(
            api,
            attempt,
            name="shared.png" if share is share_team_icon else "shared.txt",
            text=None,
            content_base64=base64.b64encode(data).decode(),
        ).json()["file"]["id"]
        still = share(api, attempt, data)
        aged(api)
        assert api.delete("/api/v2/files/" + gone, headers=headers("ana-test")).status_code == 200
        file_library.drain(api.app.state.store, api.app.state.blobs)
        assert on_disk(api, data) and still(), share.__name__
        with api.app.state.store.read() as c:
            assert c.execute("SELECT count(*) FROM blob_purges").fetchone()[0] == 0, share.__name__


def test_bytes_written_moments_ago_wait_for_a_later_purge(api):
    _, attempt = turn(api, who="ana-test")
    gone = publish(api, attempt, name="draft.md", text="Acme draft").json()["file"]["id"]
    # Another writer has stored the same bytes and not yet added its row.
    api.app.state.blobs.put(b"Acme draft", "text/markdown")
    assert api.delete("/api/v2/files/" + gone, headers=headers("ana-test")).status_code == 200
    assert on_disk(api, b"Acme draft")  # waits: written moments ago
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM blob_purges").fetchone()[0] == 1
    aged(api)
    assert file_library.drain(api.app.state.store, api.app.state.blobs) == 1
    assert not on_disk(api, b"Acme draft")


def test_page_library_filters_keep_archived_and_unreadable_pages_out(api):
    from backend.tests.helpers.company import bot

    ops = bot(api, "ops")
    public = post(api, "tasks", {"owner": "ops", "title": "Launch", "body": "Work"})["id"]
    private = post(api, "tasks", {"owner": "ops", "title": "Private", "body": "Work", "private": True}, "ben-test")[
        "id"
    ]
    post(api, "tags", {"key": "template", "label": "Template"})

    def make(name, task, html, *, stale=False, archive=False):
        fields = {
            "name": name + ".html",
            "title": name,
            "text": "<p>Launch copy</p>" + html,
            "task": task,
            "cadence": "daily",
        }
        if stale:
            with time_machine.travel(datetime.now(timezone.utc) - timedelta(days=2, minutes=1), tick=False):
                result = api.post("/api/v2/pages", json=fields, headers=headers(ops))
        else:
            result = api.post("/api/v2/pages", json=fields, headers=headers(ops))
        assert result.status_code == 200, result.text
        fid = result.json()["page"]["file_id"]
        tag = api.post(f"/api/v2/files/{fid}/tags", json={"add": ["template"]}, headers=headers(ops))
        assert tag.status_code == 200, tag.text
        if archive:
            archived = api.patch(f"/api/v2/pages/{fid}", json={"archived": True}, headers=headers(ops))
            assert archived.status_code == 200, archived.text
        return fid

    live_html = '<tico-tasks waiting-on="viewer"></tico-tasks>'
    match = make("Launch board", public, live_html, stale=True)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE pages SET live_version=0 WHERE file_id=?", (match,))
    before = api.get("/api/v2/pages", params={"page_kind": "live"}, headers=headers("cara-test"))
    assert match not in before.text
    file_library.backfill_live(api.app.state.store, api.app.state.blobs)
    outsider = bot(api, "cpo")
    assert read(api, match, outsider).status_code == 200
    assert api.post(f"/api/v2/pages/{match}/duplicate", json={}, headers=headers(outsider)).status_code == 403
    archived = make("Archived board", public, live_html, stale=True, archive=True)
    hidden = make("Private board", private, live_html, stale=True)
    static = make("Static board", public, "", stale=True)
    fresh = make("Fresh board", public, live_html)

    filters = {"page_kind": "live", "stale": "true", "tag": "template", "writer": "bot:ops", "linked": "task:" + public}
    for path, params, key, id_key in (
        ("pages", filters, "pages", "file_id"),
        ("files/search", {**filters, "kind": "page", "q": "Launch copy"}, "results", "id"),
    ):
        r = api.get(f"/api/v2/{path}", params=params, headers=headers("cara-test"))
        assert r.status_code == 200, r.text
        assert [row[id_key] for row in r.json()[key]] == [match], r.text
        assert all(fid not in r.text for fid in (archived, hidden, static, fresh))
        listed = r.json()[key][0]
        marks = listed if path == "pages" else listed["page_marks"]
        assert marks["live"] is True and marks["stale_days"] == 2
        assert marks["approved"] is False and marks["has_app"] is False
    listed = api.get("/api/v2/files", params={"stale": "true", "tag": "template"}, headers=headers("cara-test"))
    assert sorted(f["id"] for f in listed.json()["files"]) == sorted([match, static]), listed.text
    assert (
        api.get("/api/v2/files", params={"stale": "true", "kind": "image"}, headers=headers("ben-test")).status_code
        == 422
    )


def test_duplicate_retains_task_scope_and_links_to_the_source(api):
    ops = bot(api, "ops")
    task = post(api, "tasks", {"owner": "ops", "title": "Private plan", "body": "Work", "private": True}, "ben-test")[
        "id"
    ]
    html = "<p>Private launch calendar</p>"
    r = api.post("/api/v2/pages", json={"name": "private.html", "text": html, "task": task}, headers=headers(ops))
    assert r.status_code == 200, r.text
    source = r.json()["page"]["file_id"]
    url = f"/api/v2/pages/{source}/duplicate"
    body = {"title": "A second launch calendar"}
    assert api.post(url, json=body, headers=headers("cara-test")).status_code == 404
    once = {**headers("ben-test"), "idempotency-key": "new-launch-calendar"}
    made = api.post(url, json=body, headers=once)
    assert made.status_code == 200, made.text
    copied = made.json()["page"]
    assert copied["file_id"] != source and copied["task_id"] == task and copied["version"] == 1
    assert copied["updated_by"] == "human:ben"
    assert api.post(url, json=body, headers=once).json() == made.json()
    target = copied["file_id"]
    info = api.get(f"/api/v2/files/{target}/info", headers=headers("ben-test")).json()["file"]
    assert info["parent"]["id"] == source
    for fid in (target, source):
        assert api.get(f"/api/v2/files/{fid}/versions/1", headers=headers("ben-test")).text == html
        assert read(api, fid, "cara-test").status_code == 404
        assert api.get(f"/api/v2/files/{fid}/versions/1", headers=headers("cara-test")).status_code == 404
    assert (
        target
        not in api.get("/api/v2/files/search", params={"q": "launch calendar"}, headers=headers("cara-test")).text
    )
    archived = api.patch(f"/api/v2/pages/{target}", json={"archived": True}, headers=headers("ben-test"))
    assert archived.status_code == 200, archived.text
    retry = api.post(url, json=body, headers=once).json()["page"]
    assert retry["file_id"] == target and retry["archived"] is True


def test_a_private_task_run_cannot_duplicate_a_bot_wide_page(api):
    ops = bot(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    source = api.post(
        "/api/v2/pages", json={"name": "team.html", "text": "<p>Team plan</p>", "scope": "bot"}, headers=headers(ops)
    )
    assert source.status_code == 200, source.text
    fid = source.json()["page"]["file_id"]
    post(api, "tasks", {"owner": "ops", "title": "Private plan", "body": "Work", "private": True}, "ben-test")
    attempt = claim(api, machine, "ops")
    assert read(api, fid, attempt["token"]).status_code == 200
    denied = api.post(f"/api/v2/pages/{fid}/duplicate", json={}, headers=headers(attempt["token"]))
    assert denied.status_code == 403 and "Private task files stay on their task" in denied.text


def test_publishing_keeps_the_card_view_selectors_and_still_drops_scripts_and_handlers():
    """The page's own card CSS survives publishing (docs/pages.md "Widget view"); scripts and handlers never do."""
    html = (
        b"<!doctype html><html><head><style>.full-only{display:block}"
        b'[data-tico-view=card] .full-only{display:none}[data-tico-view="card"] .card-only{display:block}'
        b'[data-tico-size="small"] h2{font-size:14px}</style><script>alert(1)</script></head>'
        b'<body><h2 class="full-only" onclick="x()">Report</h2></body></html>'
    )
    cleaned, unembedded = V.clean(html, "page", base=False)
    assert b"[data-tico-view=card] .full-only{display:none}" in cleaned
    assert b'[data-tico-view="card"] .card-only{display:block}' in cleaned
    assert b'[data-tico-size="small"] h2{font-size:14px}' in cleaned
    assert b"<script" not in cleaned and b"alert" not in cleaned and b"onclick" not in cleaned
    assert unembedded == []


KIT_PAGE = '<tico-stat label="Signups" value="1,204" trend="+12%"></tico-stat><p>plan</p>'
PLAIN = "<p>no kit here</p><tico-stat-other>a page's own tag</tico-stat-other>"


@pytest.fixture
def kit_origin(api, monkeypatch):
    """Pages served from the visuals origin, where the kit runs."""
    monkeypatch.setattr(api.app.state.store.settings, "visual_origin", VISUALS)


def served(api, fid, version):
    token = V.mint(V.key_for(api.app, api.app.state.store.settings), "human:ben", fid, version)
    r = api.get(VISUALS + "/visuals/" + token)
    assert r.status_code == 200, r.text
    return r.content


def reporter(data):
    return data.encode() + b"<script>" + V.REPORTER.encode() + b"</script>"


def test_a_page_with_a_kit_tag_runs_the_kit_it_was_published_with_and_others_are_served_as_written(
    api, kit_origin, monkeypatch
):
    _, attempt = turn(api)
    made = publish(api, attempt, name="signups.html", text=KIT_PAGE)
    assert made.status_code == 200, made.text
    fid = made.json()["file"]["id"]
    plain = publish(api, attempt, name="plain.html", text=PLAIN).json()["file"]["id"]
    with api.app.state.store.read() as c:
        kits = dict(c.execute("SELECT file_id, page_kit FROM bot_file_versions WHERE file_id IN (?,?)", (fid, plain)))
    assert kits == {fid: V.KIT, plain: V.KIT}
    assert served(api, fid, 1) == reporter(KIT_PAGE) + b"<script>" + V.KITS[1] + b"</script>"
    assert served(api, plain, 1) == reporter(PLAIN), "no kit tag: the page as before"
    info = api.get(f"/api/v2/files/{fid}/info", headers=headers("ben-test")).json()["file"]
    assert api.get(info["visual_src"]).content.endswith(V.KITS[1] + b"</script>")

    # A new kit is released: the version already published keeps kit 1, the next one is pinned to kit 2.
    monkeypatch.setattr(V, "KIT", 2)
    monkeypatch.setattr(V, "KITS", {**V.KITS, 2: b"/* kit 2 */"})
    again = publish(api, attempt, name="signups.html", text=KIT_PAGE + "<p>week 2</p>")
    assert again.status_code == 200, again.text
    assert again.json()["file"]["id"] == fid
    assert served(api, fid, 1).endswith(b"<script>" + V.KITS[1] + b"</script>")
    assert served(api, fid, 2) == reporter(KIT_PAGE + "<p>week 2</p>") + b"<script>/* kit 2 */</script>"


def test_a_page_from_before_kits_is_served_without_one_even_with_a_kit_tag(api, kit_origin):
    _, attempt = turn(api)
    fid = publish(api, attempt, name="old.html", text=KIT_PAGE).json()["file"]["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_file_versions SET page_kit=NULL WHERE file_id=?", (fid,))
    assert served(api, fid, 1) == reporter(KIT_PAGE)


def answer(api, method, token="ana-test", **kwargs):
    return getattr(api, method)("/api/v2/page-history", headers=headers(token), **kwargs)


def ok(api, method, token="ana-test", **kwargs):
    r = answer(api, method, token, **kwargs)
    assert r.status_code == 200, r.text
    return r.json()


def opened(api, page, token="ana-test", **fields):
    return ok(api, "post", token, json={"page": page, **fields})["visit"]


def test_a_visit_reads_back_newest_first_as_the_contract_says(api):
    board = opened(api, "/tasks/engineering", title="Tasks,  Engineering\n")
    task = opened(api, "/tasks/engineering/412", title="Fix checkout", subject_type="task", subject_id="412")
    by_tico = opened(api, "/settings/agents", title="Settings, Agents", via="assistant")
    assert board["title"] == "Tasks, Engineering"  # one line
    assert (task["subject_type"], task["subject_id"], task["via"]) == ("task", "412", "")
    assert by_tico["via"] == "assistant"

    listed = ok(api, "get")
    assert listed == {"visits": [by_tico, task, board], "next": None}

    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    for method, result in (("get", listed), ("post", {"visit": task}), ("delete", {"cleared": 3})):
        schema = document["paths"]["/api/v2/page-history"][method]["responses"]["200"]["content"]["application/json"]
        assert conforms(result, schema["schema"], document) is None, method

    assert ok(api, "delete") == {"cleared": 3}
    assert ok(api, "get")["visits"] == []


def test_pages_follow_before_and_page_keeps_one_area(api):
    pages = ["/tasks", "/tasks/engineering", "/tasksheet", "/company", "/tasks/engineering/412"]
    made = [opened(api, page) for page in pages]

    first = ok(api, "get", params={"limit": 2})
    second = ok(api, "get", params={"limit": 2, "before": first["next"]})
    third = ok(api, "get", params={"limit": 2, "before": second["next"]})
    seen = [v["id"] for v in first["visits"] + second["visits"] + third["visits"]]
    assert seen == [v["id"] for v in reversed(made)]  # every visit once, newest first
    assert third["next"] is None

    under = ok(api, "get", params={"page": "/tasks"})["visits"]
    assert [v["page"] for v in under] == ["/tasks/engineering/412", "/tasks/engineering", "/tasks"]

    assert answer(api, "get", params={"before": "not-a-cursor"}).status_code == 422
    assert answer(api, "post", json={"page": "tasks"}).status_code == 422  # a path starts with /
    assert answer(api, "post", json={"page": "/tasks", "subject_type": "task"}).status_code == 422


def test_a_visit_past_thirty_days_never_lists_and_goes_at_the_next_visit(api):
    old = opened(api, "/company")
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE page_visits SET created_at=? WHERE id=?",
            (H.shift(H.now(), days=-page_history.KEEP_DAYS - 1), old["id"]),
        )
    assert ok(api, "get")["visits"] == []
    opened(api, "/tasks")
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM page_visits WHERE id=?", (old["id"],)).fetchone()[0] == 0


def test_a_history_is_its_persons_alone_and_a_bot_is_refused(api):
    opened(api, "/finance", title="Finance")
    # Another person, the owner included, reads only their own; clearing theirs leaves ana's.
    assert ok(api, "get", "cara-test")["visits"] == []
    assert ok(api, "delete", "cara-test") == {"cleared": 0}
    opened(api, "/company", "ben-test")
    assert [v["page"] for v in ok(api, "get", "ben-test")["visits"]] == ["/company"]
    assert [v["page"] for v in ok(api, "get")["visits"]] == ["/finance"]

    _, _, attempt = setup_attempt(api)  # a bot's own run
    for method in ("get", "post", "delete"):
        r = answer(api, method, attempt["token"], **({"json": {"page": "/finance"}} if method == "post" else {}))
        assert r.status_code == 403 and r.json()["error"]["code"] == "identity", (method, r.text)
    error, _ = call(api, "tico_page_history", {}, token=attempt["token"])
    assert error


def test_tico_reads_the_persons_history_through_its_tool(api):
    opened(api, "/tasks/engineering", title="Tasks, Engineering")
    opened(api, "/tasks/engineering/412", title="Fix checkout", subject_type="task", subject_id="412")
    opened(api, "/company", title="Company")
    opened(api, "/company", "cara-test", title="Company")
    _, attempt = assistant_turn(api, "ana-test")

    error, shown = call(api, "tico_page_history", {"page": "/tasks", "limit": 1}, token=attempt["token"])
    assert not error, shown
    [last] = shown["visits"]
    assert (last["page"], last["title"], last["subject_id"]) == ("/tasks/engineering/412", "Fix checkout", "412")
    error, older = call(api, "tico_page_history", {"page": "/tasks", "before": shown["next"]}, token=attempt["token"])
    assert not error and [v["title"] for v in older["visits"]] == ["Tasks, Engineering"]
    assert older["next"] is None


FROM_GOALS = {'page': 'goals', 'label': 'Goals'}
ROWS = [
    {'title': '120 paying teams by March'},
    {'title': 'Churn under 3% a month'},
    {'title': 'Ship the Mac app to 50 teams'},
    {'title': 'NPS above 40'},
]


def goals_owned_by_ops(api):
    machine, _ = setup(api)
    put(api, 'page-owners/goals', {'bot': 'ops'})
    return machine


def said_from(api, page, person='cara-test', text='Add these goals'):
    """The person's message to ops from `page`, and the turn it starts (its token is the bot's for that turn)."""
    dm = post(api, 'threads/dm', {'members': ['bot:ops']}, person)
    return dm, post(
        api, f"threads/{dm['id']}/messages", {'text': text, 'refs': {'from_page': FROM_GOALS | {'page': page}}}, person
    )


def goal_titles(api):
    with api.app.state.store.read() as c:
        return sorted(r['title'] for r in c.execute('SELECT title FROM goals'))


def test_a_pasted_list_becomes_one_card_and_only_the_kept_rows_are_made_as_the_person(api):
    # AC-7: four rows, "Add 4 goals"; no goal yet. Drop one and confirm: three goals, Cara's, recorded via page_chat.
    machine = goals_owned_by_ops(api)
    dm, _ = said_from(api, 'goals')
    turn = claim(api, machine)
    card = post(api, 'page-chat/cards', {'page': 'goals', 'for_person': 'human:cara', 'rows': ROWS}, turn['token'])
    action = card['action']
    assert action['status'] == 'pending' and action['proposer'] == 'page:goals'
    assert [d['field'] for d in action['diff']] == [r['title'] for r in ROWS]
    assert {d['new'] for d in action['diff']} == {'Cara'}  # each row's owner, by name: the person by default
    assert goal_titles(api) == []
    with api.app.state.store.read() as c:
        msg = H.message(c, card['message_id'])
    assert (msg['sender_id'], msg['recipient_id'], msg['conversation_id']) == ('bot:ops', 'human:cara', dm['id'])
    # The bot cannot confirm its own card, and nobody else can see Cara's.
    post(api, f"assistant/actions/{action['id']}/confirm", {}, turn['token'], expected=403)
    post(api, f"assistant/actions/{action['id']}/confirm", {}, 'ben-test', expected=404)
    done = post(api, f"assistant/actions/{action['id']}/confirm", {'drop': [2]}, 'cara-test')['action']
    assert done['status'] == 'done', done
    assert goal_titles(api) == sorted(r['title'] for i, r in enumerate(ROWS) if i != 2)
    with api.app.state.store.read() as c:
        owners = {r['owner_id'] for r in c.execute('SELECT owner_id FROM goals')}
        made = [
            (r['actor'], json.loads(r['detail'] or '{}').get('via'))
            for r in c.execute("SELECT actor, detail FROM events WHERE action='goal.create'")
        ]
    assert owners == {'human:cara'}
    assert made == [('human:cara', 'page_chat')] * 3
    # What ran is what was kept: the stored card lists three steps and three lines, so the dropped one can never run
    # later and a reloaded card never shows it as made.
    assert len(done['body']['actions']) == 3
    stored = get(api, f"assistant/actions/{action['id']}", 'cara-test')['action']
    assert [d['field'] for d in stored['diff']] == [r['title'] for i, r in enumerate(ROWS) if i != 2]
    assert len(stored['body']['actions']) == 3
    # Its words name the three that ran, with no drop hint left: the chat and the record never say four.
    assert (stored['summary'], stored['description']) == ('Add 3 goals', '3 goals, owned by you.')
    with api.app.state.store.read() as c:
        said = [
            json.loads(r['detail'])['summary']
            for r in c.execute("SELECT detail FROM events WHERE action='assistant.action.confirmed'")
        ]
    assert said == ['Add 3 goals']


def test_a_card_with_every_row_dropped_or_a_drop_out_of_range_makes_nothing(api):
    machine = goals_owned_by_ops(api)
    said_from(api, 'goals')
    turn = claim(api, machine)
    card = post(api, 'page-chat/cards', {'page': 'goals', 'for_person': 'human:cara', 'rows': ROWS[:2]}, turn['token'])
    aid = card['action']['id']
    post(api, f"assistant/actions/{aid}/confirm", {'drop': [0, 1]}, 'cara-test', expected=422)
    post(api, f"assistant/actions/{aid}/confirm", {'drop': [5]}, 'cara-test', expected=422)
    assert goal_titles(api) == []
    done = post(api, f"assistant/actions/{aid}/confirm", {}, 'cara-test')['action']
    assert (done['status'], done['summary'], done['description']) == ('done', 'Add 2 goals', '2 goals, owned by you.')
    assert goal_titles(api) == sorted(r['title'] for r in ROWS[:2])


def test_only_the_goals_owner_for_a_person_who_just_wrote_from_goals_gets_a_card(api):
    # AC-8: not the page's owner, or no message from Goals in the last 30 minutes: 403 and no card.
    machine = goals_owned_by_ops(api)
    said_from(api, 'listening')  # from another page: not a Goals request
    turn = claim(api, machine)
    body = {'page': 'goals', 'for_person': 'human:cara', 'rows': ROWS}
    post(api, 'page-chat/cards', body, turn['token'], expected=403)
    post(api, 'page-chat/cards', {**body, 'for_person': 'human:ben'}, turn['token'], expected=403)
    _, sent = said_from(api, 'goals')
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE messages SET created_at=? WHERE id=?', (H.shift(H.now(), minutes=-31), sent['id']))
    post(api, 'page-chat/cards', body, turn['token'], expected=403)
    with api.app.state.store.transaction() as c:
        c.execute('UPDATE messages SET created_at=? WHERE id=?', (H.now(), sent['id']))
    # Goals moves to another owner: ops' card is refused at once.
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO bots(id,slug,display_name,state) VALUES('general-manager','general-manager','General Manager','active')"
        )
    put(api, 'page-owners/goals', {'bot': 'general-manager'})
    post(api, 'page-chat/cards', body, turn['token'], expected=403)
    # A person cannot make a card for themselves, and only Goals takes cards.
    post(api, 'page-chat/cards', body, 'cara-test', expected=403)
    put(api, 'page-owners/goals', {'bot': 'ops'})
    post(api, 'page-chat/cards', {**body, 'page': 'listening'}, turn['token'], expected=422)
    with api.app.state.store.read() as c:
        assert c.execute('SELECT count(*) FROM assistant_actions').fetchone()[0] == 0
    assert post(api, 'page-chat/cards', body, turn['token'])['action']['status'] == 'pending'


def test_a_card_takes_one_to_fifty_rows_each_with_a_title(api):
    machine = goals_owned_by_ops(api)
    said_from(api, 'goals')
    turn = claim(api, machine)
    for rows in ([], [{'title': f'Goal {n}'} for n in range(51)], [{'title': ''}], [{'title': 'x', 'colour': 'red'}]):
        post(
            api,
            'page-chat/cards',
            {'page': 'goals', 'for_person': 'human:cara', 'rows': rows},
            turn['token'],
            expected=422,
        )
    assert goal_titles(api) == []


def test_a_bot_that_does_not_own_goals_gets_no_card_even_while_the_person_writes_to_the_owner(api):
    # AC-8, the owner half alone: Cara's Goals message to the owner is fresh; ops, no longer the owner, is refused.
    machine = goals_owned_by_ops(api)
    said_from(api, 'goals')
    turn = claim(api, machine)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO bots(id,slug,display_name,state) VALUES('general-manager','general-manager','General Manager','active')"
        )
    put(api, 'page-owners/goals', {'bot': 'general-manager'})
    dm = post(api, 'threads/dm', {'members': ['bot:general-manager']}, 'cara-test')
    post(
        api, f"threads/{dm['id']}/messages", {'text': 'Add these goals', 'refs': {'from_page': FROM_GOALS}}, 'cara-test'
    )
    post(
        api, 'page-chat/cards', {'page': 'goals', 'for_person': 'human:cara', 'rows': ROWS}, turn['token'], expected=403
    )
    with api.app.state.store.read() as c:
        assert c.execute('SELECT count(*) FROM assistant_actions').fetchone()[0] == 0


def test_a_card_goes_only_into_the_persons_own_chat_with_the_bot(api):
    # A Goals message in a chat someone else is in is not the person's own chat with the owner: no card there.
    machine = goals_owned_by_ops(api)
    dm, _ = said_from(api, 'goals')
    turn = claim(api, machine)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO thread_members(id, thread_id, actor, added_by, created_at, updated_at) "
            "VALUES(?, ?, 'human:ben', 'human:cara', ?, ?)",
            (H.new_id(), dm['id'], H.now(), H.now()),
        )
    post(
        api, 'page-chat/cards', {'page': 'goals', 'for_person': 'human:cara', 'rows': ROWS}, turn['token'], expected=403
    )
    with api.app.state.store.read() as c:
        assert c.execute('SELECT count(*) FROM assistant_actions').fetchone()[0] == 0


def test_a_stored_page_card_with_another_route_runs_nothing(api):
    # A Goals card holds only POST /api/v2/goals steps: one stored with any other route, though a valid task, fails at
    # Confirm and nothing runs. steps_of is the only guard here: auth's check lets through any step stored on the card.
    machine = goals_owned_by_ops(api)
    said_from(api, 'goals')
    turn = claim(api, machine)
    card = post(api, 'page-chat/cards', {'page': 'goals', 'for_person': 'human:cara', 'rows': ROWS[:1]}, turn['token'])
    other = {
        'actions': [
            {
                'method': 'POST',
                'path': '/api/v2/tasks',
                'body': {'title': 'Not a goal', 'body': 'A valid task', 'owner': 'human:cara'},
            }
        ]
    }
    with api.app.state.store.transaction() as c:
        tasks = c.execute('SELECT count(*) FROM tasks').fetchone()[0]
        c.execute('UPDATE assistant_actions SET body=? WHERE id=?', (json.dumps(other), card['action']['id']))
    done = post(api, f"assistant/actions/{card['action']['id']}/confirm", {}, 'cara-test')['action']
    assert done['status'] == 'failed', done
    with api.app.state.store.read() as c:
        assert c.execute('SELECT count(*) FROM tasks').fetchone()[0] == tasks
    assert goal_titles(api) == []


def publish_page(api, token="ana-test", text="<p>Report</p>", **fields):
    return api.post("/api/v2/pages", json={"name": "report.html", "text": text, **fields}, headers=headers(token))


def page_of(response):
    assert response.status_code == 200, response.text
    return response.json()["page"]


def test_a_pages_words_are_read_while_others_can_write(api, monkeypatch):
    """A large page takes seconds to read for search; every other save would wait behind it."""
    real, path = file_library.extract, api.app.state.store.settings.db_path
    read = []

    def extract(mime, data, full=False):
        with closing(sqlite3.connect(path, timeout=0)) as other:
            other.execute("BEGIN IMMEDIATE")  # refused at once while the publish holds the write lock
            other.rollback()
        read.append(mime)
        return real(mime, data, full)

    monkeypatch.setattr(file_library, "extract", extract)
    made = page_of(publish_page(api, text="<title>Harbour plan</title><p>Seaway</p>"))
    assert read == ["text/html"]
    with api.app.state.store.read() as c:
        words = c.execute(
            "SELECT t.text FROM file_text t JOIN file_text_state s ON s.doc=t.rowid WHERE s.file_id=?",
            (made["file_id"],),
        ).fetchone()[0]
    assert "Seaway" in words


def report_task(api, title="Report"):
    return post(api, "tasks", {"owner": "ops", "title": title, "body": "Check the report"})["id"]


def link_spec(api, fid, tid):
    return post(api, f"pages/{fid}/links", {"target": "task:" + tid, "role": "Spec"})


def spec_task(c, title):
    return X.new_task(c, X.ANA, title, "page-write", assignee="bot:ops")["id"]


def approval_task(api):
    with api.app.state.store.transaction() as c:
        X.pipeline(
            c,
            "page-write",
            "Page write",
            (
                {
                    "name": "Spec",
                    "owner": "bot:ops",
                    "requirements": [
                        {"kind": "page", "line": "Spec", "settings": {"document": "Spec"}, "who_oks": "people_only"}
                    ],
                },
                {"name": "Build", "owner": "bot:ops"},
            ),
        )
        return spec_task(c, "Review the primary Spec")


def submission(c, tid):
    row = E.task(c, tid)
    (requirement,) = R.for_visit(c, row["visit"])
    return task_pages.current_pages(c, row["visit"]["id"], requirement["id"])


def versions(api, tid):
    with api.app.state.store.read() as c:
        return {p["file_id"]: p["version"] for p in submission(c, tid)}


def test_by_id_publish_uses_normal_turn_provenance(api):
    ops = bot(api, "ops")
    _, own = turn(api)
    _, foreign = turn(api, bot="finance")
    fid = page_of(publish_page(api, ops, task=report_task(api)))["file_id"]

    refused = publish_page(api, ops, "<p>Other bot's turn</p>", page=fid, attempt=foreign["id"])
    assert refused.status_code == 403, refused.text
    revised = page_of(publish_page(api, own["token"], "<p>Own turn</p>", page=fid, attempt=foreign["id"]))
    assert revised["version"] == 2
    with api.app.state.store.read() as c:
        assert (
            c.execute("SELECT attempt_id FROM bot_file_versions WHERE file_id=? AND version=2", (fid,)).fetchone()[0]
            == own["id"]
        )


def test_new_document_role_gets_its_own_series_even_with_the_same_filename(api):
    ops, tid = bot(api, "ops"), report_task(api)
    spec = page_of(publish_page(api, ops, "<p>Design</p>", task=tid, **{"as": "Spec"}))
    report = page_of(publish_page(api, ops, "<p>QA result</p>", task=tid, **{"as": "QA report"}))
    assert spec["file_id"] != report["file_id"] and report["version"] == 1
    shown = get(api, f"pages/{spec['file_id']}")["page"]
    assert shown["version"] == 1
    assert {link["role"] for link in shown["links"] if link["target"] == "task:" + tid} == {"Spec"}


def test_filename_publish_checks_the_existing_pages_write_permission(api):
    fid = page_of(publish_page(api, "cara-test", scope="bot"))["file_id"]
    post(api, f"pages/{fid}/links", {"target": "human:ana", "role": "writer"})
    unlinked = api.delete(
        f"/api/v2/pages/{fid}/links", params={"target": "human:cara", "role": "writer"}, headers=headers()
    )
    assert unlinked.status_code == 200, unlinked.text
    shown = get(api, f"pages/{fid}", "cara-test")["page"]
    assert not shown["may_write"]
    refused = publish_page(api, "cara-test", "<p>Later version</p>", scope="bot")
    assert refused.status_code == 403, refused.text


def test_legacy_spec_checks_task_comment_permission_before_writing(api):
    finance, tid = bot(api, "finance"), report_task(api)
    assert get(api, f"tasks/{tid}", finance)["task"]["id"] == tid
    fid = page_of(publish_page(api, finance, scope="bot"))["file_id"]
    for role in ({"as": "Spec"}, {"spec": True}):
        refused = publish_page(api, finance, "<p>Proposed Spec</p>", page=fid, task=tid, **role)
        assert refused.status_code == 403, refused.text
    assert get(api, f"pages/{fid}", finance)["page"]["version"] == 1


def test_plain_attachment_keeps_the_tasks_document_in_its_own_series(api):
    tid = report_task(api)
    fid = page_of(publish_page(api, task=tid, **{"as": "Spec"}))["file_id"]
    uploaded = post(api, f"tasks/{tid}/files", {"name": "report.html", "text": "<p>Ordinary attachment</p>"})
    assert uploaded["file_id"] != fid and uploaded["version"] == 1
    assert get(api, f"pages/{fid}")["page"]["version"] == 1


def test_plain_attachment_can_continue_a_page_used_as_another_tasks_document(api):
    tid = report_task(api)
    fid = page_of(publish_page(api, task=tid, **{"as": "Spec"}))["file_id"]
    link_spec(api, fid, report_task(api, "Shared report"))
    removed = api.delete(
        f"/api/v2/pages/{fid}/links", params={"target": "task:" + tid, "role": "Spec"}, headers=headers()
    )
    assert removed.status_code == 200, removed.text
    uploaded = post(api, f"tasks/{tid}/files", {"name": "report.html", "text": "<p>Ordinary attachment</p>"})
    assert uploaded["file_id"] == fid and uploaded["version"] == 2
    assert get(api, f"pages/{fid}")["page"]["version"] == 2


def test_document_link_and_archive_changes_reconcile_the_open_approval(api):
    tid = approval_task(api)
    first = page_of(publish_page(api, task=tid, **{"as": "Spec"}))["file_id"]
    with api.app.state.store.transaction() as c:
        (submitted,) = submission(c, tid)
        _say(c, submitted, "met")
    second_text = "<p>Another Spec</p>"
    second = page_of(publish_page(api, text=second_text, name="second.html"))["file_id"]
    link_spec(api, second, tid)
    assert versions(api, tid) == {first: 1, second: 1}
    with api.app.state.store.read() as c:
        (standing,) = R.standings(c, E.task(c, tid))
        assert standing.on == R.JEV

    archived = api.patch(f"/api/v2/pages/{second}", json={"archived": True}, headers=headers())
    assert page_of(archived)["archived"]
    assert versions(api, tid) == {first: 1}
    # Publishing unchanged HTML stays archived and leaves the remaining submission in place.
    assert page_of(publish_page(api, text=second_text, page=second))["archived"]
    assert versions(api, tid) == {first: 1}
    with api.app.state.store.read() as c:
        (standing,) = R.standings(c, E.task(c, tid))
        assert standing.state == R.WAITING and standing.on != R.JEV

    restored = api.patch(f"/api/v2/pages/{second}", json={"archived": False}, headers=headers())
    assert not page_of(restored)["archived"]
    assert versions(api, tid) == {first: 1, second: 1}
    unlinked = api.delete(
        f"/api/v2/pages/{second}/links", params={"target": "task:" + tid, "role": "Spec"}, headers=headers()
    )
    assert unlinked.status_code == 200, unlinked.text
    assert versions(api, tid) == {first: 1}

    assert page_of(publish_page(api, text="<p>Revised separately</p>", page=second))["version"] == 2
    link_spec(api, second, tid)
    assert versions(api, tid) == {first: 1, second: 2}


def test_legacy_document_upload_resubmits_shared_page_for_both_tasks(api):
    first = approval_task(api)
    with api.app.state.store.transaction() as c:
        second = spec_task(c, "Review the shared Spec")
    fid = page_of(publish_page(api, task=first, **{"as": "Spec"}))["file_id"]
    link_spec(api, fid, second)
    # Give both approvals an explicit submission so the test isolates updating the shared version.
    assert page_of(publish_page(api, text="<p>Shared Spec</p>", page=fid))["version"] == 2
    assert versions(api, first) == versions(api, second) == {fid: 2}

    revised = post(api, f"tasks/{first}/files", {"document": "Spec", "text": "<p>Revised Spec</p>"})
    assert revised["file_id"] == fid and revised["submitted"]["version"] == 3
    assert versions(api, first) == versions(api, second) == {fid: 3}
