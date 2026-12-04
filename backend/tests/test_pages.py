"""Pages, Library › Files, file search and hard delete (docs/pages.md, docs/files.md). Visibility first: a page or
file the reader may not read leaves no title, count or text anywhere."""

import base64
import hashlib
import json

import pytest
import time_machine
from datetime import datetime, timedelta, timezone

from backend import blobs as B, file_library, pages as P
from backend.store import H, encode
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner  # noqa: F401  (fixtures)
from backend.tests.helpers.company import bot
from backend.tests.helpers.groups import send
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.pages import HTML, page, read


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
    # A teammate outside the DM's snapshotted Listed audience cannot read the page; company Owner manages all pages.
    assert read(api, fid, "cara-test").status_code == 404
    many = api.get("/api/v2/pages", params={"ids": fid}, headers=headers("cara-test")).json()
    assert many == {"pages": []}
    assert "Engineering" not in api.get("/api/v2/pages", headers=headers("cara-test")).text
    assert read(api, fid, "ana-test").status_code == 200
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


def test_latest_pages_lists_current_pages_only(api):
    _, attempt = turn(api)
    old = page(api, attempt).json()["page"]["file_id"]
    new = page(api, attempt, name="weekly-2.html", data=HTML + b"<p>v2</p>", replaces=old).json()["page"]["file_id"]
    publish(api, attempt, name="notes.html", text="<p>not a page</p>")  # an HTML file, never published as a page
    card = api.post("/api/v2/cards", json={"template": "latest_pages", "place": "bot:ops"}, headers=headers())
    assert card.status_code == 200, card.text
    shown = api.get("/api/v2/cards?ids=" + card.json()["card"]["id"], headers=headers("ben-test")).json()
    latest = shown["cards"][0]["data"]
    assert [p["file_id"] for p in latest["pages"]] == [new]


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
    # Non-manager outsider sees neither the DM's documents nor its snapshotted Listed page.
    assert api.get("/api/v2/files", headers=headers("cara-test")).json() == {
        "files": [],
        "has_more": False,
        "next_cursor": None,
    }
    # Company Owner manages pages (own-permissions) but still sees none of the DM's non-page documents.
    ana_docs = api.get("/api/v2/files?kind=document", headers=headers("ana-test")).json()
    assert ana_docs == {"files": [], "has_more": False, "next_cursor": None}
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


def share_market_evidence(api, attempt, data):
    from types import SimpleNamespace

    with api.app.state.store.transaction() as c:
        digest = api.app.state.blobs.put(data, "text/plain")
        bid = B.register(c, SimpleNamespace(actor="seed"), digest, len(data), "evidence.txt", "text/plain")["id"]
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
        share_market_evidence,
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
