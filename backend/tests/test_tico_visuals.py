"""Tico file hosting 1b, the app half (Dev 458): a page or SVG held in Tico's bucket shows inline from the company's
ticofiles.com address, from a hosted copy stored beside it with the policy slots the edge reads (Dev 457, docs/files.md),
through a five-minute signed link handed out only after the reader is checked. Fake S3, HQ and edge: no network."""

import base64
import hashlib
import hmac
import time
import urllib.parse
import urllib.request

import time_machine

from backend import file_metadata, tico_storage
from backend import visuals as V
from backend.tests.helpers.api import headers, post  # noqa: F401
from backend.tests.helpers.storage_delivery import task
from backend.tests.helpers.tico_storage import ADDRESS, SIGNING, Owner, on, tico  # noqa: F401
from backend.tests.helpers.visuals import task_with_file

PAGE = '<p>funnel</p><tico-badge>Live</tico-badge><img src="https://tracker.example/p.gif"><script>steal()</script>'
SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>'


def page_and_svg(api, tid=None, private=False):
    """A page and an SVG on a task, posted on a comment: (task id, {name: file id}, the comment)."""
    if tid is None:
        tid, page, _ = task_with_file(api, private=private, name="funnel.html", text=PAGE)
    else:
        made = api.post(
            f"/api/v2/tasks/{tid}/files", json={"name": "funnel.html", "text": PAGE}, headers=headers("ben-test")
        )
        assert made.status_code == 200, made.text
        page = made.json()["file_id"]
    svg = api.post(f"/api/v2/tasks/{tid}/files", json={"name": "logo.svg", "text": SVG}, headers=headers("ben-test"))
    assert svg.status_code == 200, svg.text
    svg = svg.json()["file_id"]
    r = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={
            "text": "Both",
            "attachments": [{"ref": f"{page}@1", "title": "Funnel"}, {"ref": f"{svg}@1", "title": "Logo"}],
        },
        headers=headers("ben-test"),
    )
    assert r.status_code == 200, r.text
    return tid, {"page": page, "svg": svg}, r.json()["comment"]


def items(api, tid, comment, who="ben-test"):
    listed = api.get(f"/api/v2/tasks/{tid}/comments", headers=headers(who))
    assert listed.status_code == 200, listed.text
    return {
        a["kind"]: a
        for a in next(m for m in listed.json()["comments"] if m["id"] == comment["id"])["refs"]["attachments"]
    }


def visuals_in(bucket):
    return {k: v for k, v in bucket.objects.items() if k.startswith("c/acme/visuals/")}


def check_link(location, signed_at):
    """The signed link's path, checked as the edge does (Dev 457 R6): host, path and expiry under HMAC. The link was
    signed with the clock standing at `signed_at`."""
    link = urllib.parse.urlsplit(location)
    query = dict(urllib.parse.parse_qsl(link.query))
    assert (link.scheme, link.netloc) == ("https", ADDRESS) and link.path.startswith("/visuals/"), location
    name = link.path.rsplit("/", 1)[1]
    assert link.path == f"/visuals/{name[:2]}/{name}" and len(name) == 64
    assert int(query["e"]) == signed_at + tico_storage.LINK_SECONDS and query["k"] == "k1"
    mac = hmac.new(SIGNING.encode(), f"{ADDRESS}\n{link.path}\n{query['e']}".encode(), hashlib.sha256).digest()
    assert query["s"] == base64.urlsafe_b64encode(mac).rstrip(b"=").decode()
    assert "tico-files-us" not in location and "amazonaws" not in location
    return link.path


def follow(api, src, who_ok=True):
    signed_at = int(time.time())
    with time_machine.travel(signed_at, tick=False):  # the clock stands still while the link is signed
        sent = api.get(src, follow_redirects=False)
    assert sent.status_code == 302, (sent.status_code, sent.text)
    assert sent.headers["cache-control"] == "private, no-store" and sent.headers["referrer-policy"] == "no-referrer"
    assert "set-cookie" not in sent.headers
    return sent.headers["location"], check_link(sent.headers["location"], signed_at)


def test_a_page_and_an_svg_uploaded_to_tico_storage_show_inline_from_the_companys_address(api, tico):
    """Spec 1b: stored there at upload with its hosted copy beside it, typed, inline and with the policy slots; the
    reader gets a `src` on the app's own route, which sends them to a signed link to the copy. Making and checking
    the copy reads nothing back through the edge, so nothing is counted as delivered for it."""
    made, hq, sync = tico
    sync(on())
    settings = api.app.state.store.settings
    assert settings.visual_origin == "", "a self-hosted company with no visual address of its own"
    tid, files, comment = page_and_svg(api)
    bucket = made["AKIATICOHOSTING0001"]
    copies = visuals_in(bucket)
    # Each page and SVG stored there: the page as written (posted as it is) and the SVG.
    assert len(copies) == 2, sorted(bucket.objects)
    delivered = hq.edge.delivered.get(ADDRESS, 0)

    class Unread:  # a read there is through the company's address, as delivery
        directory = api.app.state.blobs.directory

        def open_range(self, *args, **kwargs):
            raise AssertionError("the media worker read an SVG it derives nothing from")

    with api.app.state.store.read() as c:
        svg = dict(
            c.execute("SELECT *, NULL AS poster_blob_id FROM blobs WHERE content_type='image/svg+xml'").fetchone()
        )
    file_metadata.Metadata(api.app.state.store, Unread()).process(svg)

    shown = items(api, tid, comment)
    for kind in ("page", "svg"):
        a = shown[kind]
        assert a["src"] and a["src"].startswith("/visuals/") and "open" not in a, a
        location, path = follow(api, a["src"])
        key = "c/acme" + path
        assert key in copies, (key, sorted(copies))
        body = copies[key]
        kind_type, how = bucket.meta[key]
        meta = bucket.metadata[key]
        # A page asks for the open template; an SVG keeps the closed one every deployed edge serves.
        assert how == "inline" and "tico-visual-script" not in meta
        assert meta["tico-visual-policy-version"] == {"page": "2", "svg": "1"}[kind]
        assert meta["sha256"] == hashlib.sha256(body).hexdigest()
        assert (
            meta["tico-visual-ancestors"].split()
            == [x for x in V.ancestors(settings) if tico_storage.ANCESTOR.match(x)][:8]
        )
        if kind == "page":
            assert kind_type == "text/html; charset=utf-8"
            assert (
                body
                == PAGE.encode() + b"<script>" + V.REPORTER.encode() + b"</script><script>" + V.KITS[1] + b"</script>"
            ), "as written, plus the reporter and the page kit it uses"
        else:
            assert kind_type == "image/svg+xml"
            assert body == V.clean(SVG.encode(), "svg")[0]
        # The edge serves the copy on that link.
        served = hq.edge(urllib.request.Request(location), 60).read()
        assert served == body
        delivered += len(served)  # this test's own read on the link, counted as delivery

    assert hq.edge.delivered.get(ADDRESS, 0) == delivered, (
        "made at upload and checked by S3's own SHA-256: nothing read back through the edge for it"
    )
    # The app's own route never serves the page itself: a HEAD is sent on too, and nothing on it streams the bytes.
    assert api.head(shown["page"]["src"], follow_redirects=False).status_code == 302


def test_a_person_without_access_gets_no_link_and_access_is_checked_on_every_request(api, tico):
    made, hq, sync = tico
    sync(on())
    tid, files, comment = page_and_svg(api, private=True)
    for kind, fid in files.items():
        forged = V.mint(V.key_for(api.app, api.app.state.store.settings), "human:cara", fid, 1)
        refused = api.get("/visuals/" + forged, follow_redirects=False)
        assert refused.status_code == 404 and "location" not in refused.headers, kind
        assert ADDRESS not in refused.text
    refused = api.get(f"/api/v2/tasks/{tid}/comments", headers=headers("cara-test"))
    assert refused.status_code in (403, 404) and ADDRESS not in refused.text
    shown = items(api, tid, comment)
    follow(api, shown["page"]["src"])
    # Ben loses the task (moved to someone else, private): his address stops working on the next request.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_files SET archived=1 WHERE id=?", (files["page"],))
    gone = api.get(shown["page"]["src"], follow_redirects=False)
    assert gone.status_code == 404 and "location" not in gone.headers


def test_an_old_page_in_tico_storage_gets_its_copy_on_first_view(api, tico):
    """A page uploaded there before 1b has no copy: the first view makes it (reading the page once through the
    company's address, as the view itself would) and later views use it."""
    made, hq, sync = tico
    sync(on())
    tid, files, comment = page_and_svg(api)
    bucket = made["AKIATICOHOSTING0001"]
    for key in list(visuals_in(bucket)):  # as if stored before this change
        del bucket.objects[key]
    api.app.state.blobs._edge_seen.clear()
    shown = items(api, tid, comment)
    assert shown["page"]["src"] and shown["svg"]["src"], "still inline: the copy can be made now"
    before = hq.edge.delivered.get(ADDRESS, 0)
    follow(api, shown["page"]["src"])
    follow(api, shown["svg"]["src"])
    assert len(visuals_in(bucket)) == 2
    first = hq.edge.delivered[ADDRESS] - before
    assert first == shown["page"]["size"] + shown["svg"]["size"], "each posted version read once, to copy it"
    follow(api, shown["page"]["src"])
    assert hq.edge.delivered[ADDRESS] - before == first, "later views use the copy"


def test_move_existing_files_stores_the_copy_and_until_then_a_page_on_disk_stays_a_card(api, tico):
    made, hq, sync = tico
    tid, files, comment = page_and_svg(api)  # on the server's disk, before file hosting
    sync(on())
    shown = items(api, tid, comment)
    for kind in ("page", "svg"):
        assert shown[kind]["src"] is None and shown[kind]["open"] is True, "not in Tico's bucket yet: a card"
        token = V.mint(
            V.key_for(api.app, api.app.state.store.settings),
            "human:ben",
            shown[kind]["file_id"],
            shown[kind]["version"],
        )
        assert api.get("/visuals/" + token, follow_redirects=False).status_code == 404
    size = api.get("/api/v2/system/storage/move", headers=headers()).json()["estimate"]["bytes"]
    delivered = dict(hq.edge.delivered)
    tico_storage.start_move(api.app.state.store, api.app.state.blobs, Owner(), size, wait=True)
    assert hq.edge.delivered == delivered, "the copies are made from the bytes moved, nothing read back"
    bucket = made["AKIATICOHOSTING0001"]
    assert len(visuals_in(bucket)) == 2, "the page as written and the SVG"
    shown = items(api, tid, comment)
    for kind in ("page", "svg"):
        follow(api, shown[kind]["src"])
    assert hq.edge.delivered == delivered


def test_a_copy_that_does_not_check_out_is_never_linked(api, tico):
    """The company holds write keys for its folder: an object already at the copy's path that is not the copy (other
    bytes, type or policy slots) is not linked, and the app's own address still doesn't serve the page."""
    made, hq, sync = tico
    sync(on())
    tid, files, comment = page_and_svg(api)
    bucket = made["AKIATICOHOSTING0001"]
    shown = items(api, tid, comment)
    _, path = follow(api, shown["page"]["src"])
    key = "c/acme" + path
    copy = bucket.objects[key]
    bucket.objects[key] = b"<script>evil()</script>"
    api.app.state.blobs._edge_seen.clear()
    refused = api.get(shown["page"]["src"], follow_redirects=False)
    assert refused.status_code == 404 and "location" not in refused.headers
    assert b"evil" not in refused.content
    bucket.objects[key] = copy
    for meta in (
        {"tico-visual-ancestors": "*"},
        {"tico-visual-script": "'unsafe-inline'"},
        {"tico-visual-sandbox": "allow-same-origin"},
    ):
        saved = dict(bucket.metadata[key])
        bucket.metadata[key].update(meta)
        api.app.state.blobs._edge_seen.clear()
        assert api.get(shown["page"]["src"], follow_redirects=False).status_code == 404, meta
        bucket.metadata[key] = saved
    api.app.state.blobs._edge_seen.clear()
    follow(api, shown["page"]["src"])


def test_when_credits_run_out_pages_with_a_copy_stay_inline_and_one_without_is_a_card(api, tico):
    """No copy is made while Tico's bucket takes no new files; one made before keeps showing."""
    made, hq, sync = tico
    sync(on())
    tid, files, comment = page_and_svg(api)
    bucket = made["AKIATICOHOSTING0001"]
    svg_path = follow(api, items(api, tid, comment)["svg"]["src"])[1]
    page_path = follow(api, items(api, tid, comment)["page"]["src"])[1]
    del bucket.objects["c/acme" + page_path]
    api.app.state.blobs._edge_seen.clear()
    sync(on("credits_out"))
    shown = items(api, tid, comment)
    assert shown["page"]["src"] is None and shown["page"]["open"] is True
    assert follow(api, shown["svg"]["src"])[1] == svg_path
    puts = len(bucket.calls)
    token = V.mint(
        V.key_for(api.app, api.app.state.store.settings), "human:ben", files["page"], shown["page"]["version"]
    )
    assert api.get("/visuals/" + token, follow_redirects=False).status_code == 404
    assert len(bucket.calls) == puts, "nothing written to a place that takes no new files"


def test_pictures_still_redirect_and_other_files_are_unchanged(api, tico):
    """1a is unchanged: the copy is made for pages and SVG only, never for other files."""
    made, hq, sync = tico
    sync(on())
    tid = task(api)
    made_file = api.post(
        f"/api/v2/tasks/{tid}/files", files={"file": ("notes.txt", b"plain words")}, headers=headers("ana-test")
    )
    assert made_file.status_code == 200
    assert not visuals_in(made["AKIATICOHOSTING0001"])
    assert tico_storage.visual_kind("text/plain", 10) is None and tico_storage.visual_kind("image/png", 10) is None
    assert tico_storage.visual_kind("text/html", V.LIMITS["page"] + 1) is None


def config(api, who="ben-test"):
    found = api.get("/api/v2/config", headers=headers(who))
    assert found.status_code == 200, found.text
    return found.json()


def test_config_says_pages_show_from_file_hosting_and_names_its_address_for_the_desktop_app(api, tico, monkeypatch):
    """The desktop app follows a frame only to the address the signed-in config names (desktop/src/main/shell.ts filesOrigin), and
    Settings says whether pages show inline: hosted while Tico's bucket takes new files; off or a visual address of
    its own, nothing about file hosting."""
    made, hq, sync = tico
    settings = api.app.state.store.settings
    seen = config(api)
    assert (seen["visuals"], seen["visual_files"]) == ("media", "")
    sync(on())
    seen = config(api)
    assert (seen["visuals"], seen["visual_files"]) == ("hosted", "https://" + ADDRESS)
    assert SIGNING not in api.get("/api/v2/config", headers=headers()).text
    outside = api.get("/api/v2/config")
    assert outside.status_code == 401 and ADDRESS not in outside.text
    sync(on("credits_out"))
    seen = config(api)
    assert (seen["visuals"], seen["visual_files"]) == ("media", "https://" + ADDRESS), (
        "pages with a copy still show from there, so the app keeps following frames to it"
    )
    sync(on())
    monkeypatch.setattr(settings, "visual_origin", "https://visuals.acme.example")
    seen = config(api)
    assert (seen["visuals"], seen["visual_files"]) == ("full", "")


def test_src_for_one_file_version_follows_the_same_rules_as_a_message(api, tico):
    """Pages (backend/pages.py) ask for one version's `src` here: a reader who may read it gets the app's own route
    on to the company's address; one who may not, a file on disk, or a type that never shows inline gets None."""
    made, hq, sync = tico
    _, disk_page, _ = task_with_file(api, private=False, name="old.html", text="<p>on this server's disk</p>")
    sync(on())
    tid, files, _ = page_and_svg(api, private=True)
    app, settings = api.app, api.app.state.store.settings
    with app.state.store.read() as c:
        ben, cara = (app.state.auth.identity_for_actor(c, a) for a in ("human:ben", "human:cara"))
        src = V.src_for(app, settings, c, ben, files["page"], 1)
        assert V.src_for(app, settings, c, cara, files["page"], 1) is None
        assert V.src_for(app, settings, c, ben, disk_page, 1) is None, "not in Tico's bucket: an Open card"
        assert V.src_for(app, settings, c, ben, files["page"], 99) is None
    assert src.startswith("/visuals/")
    follow(api, src)
    notes = api.post(f"/api/v2/tasks/{tid}/files", files={"file": ("notes.txt", b"plain")}, headers=headers("ben-test"))
    with app.state.store.read() as c:
        assert V.src_for(app, settings, c, ben, notes.json()["file_id"], 1) is None


def test_an_svgs_hosted_copy_keeps_its_name_and_closed_template_so_an_edge_not_yet_redeployed_still_serves_it():
    """Only pages moved to the edge's open template (version 2). An SVG's copy is the one made before, by name and
    metadata, so the deployed edge (which knows only version 1) keeps serving it and no copy is made again."""
    digest, ancestors = "ab" * 32, ["'self'", "https://tico.acme.example"]
    before = hashlib.sha256(
        "\n".join(["tico-visual", "2", "svg", digest, " ".join(ancestors), ""]).encode()
    ).hexdigest()
    path, meta = tico_storage._visual(digest, "svg", ancestors)
    assert path == f"/visuals/{before[:2]}/{before}"
    assert meta == {"tico-visual-policy-version": "1", "tico-visual-ancestors": " ".join(ancestors)}
    page, page_meta = tico_storage._visual(digest, "page", ancestors)
    assert page != path and page_meta["tico-visual-policy-version"] == "2"


def test_purging_a_deleted_page_removes_its_copy_from_before_pages_ran_as_written_too(tmp_path):
    """A page copied before this release has its copy at the old name (copy 2, policy 1, the reporter of then in its
    script slot). Nothing reads it now, so purging the page's bytes deletes that copy as well as the current one and
    one per page kit; an SVG has one name."""
    import threading
    from types import SimpleNamespace

    from backend.blobs import Blobs

    digest, ancestors = "cd" * 32, ["'self'", "https://tico.acme.example"]
    old = hashlib.sha256(
        "\n".join(["tico-visual", "2", "page", digest, " ".join(ancestors), tico_storage.OLD_PAGE_SCRIPT]).encode()
    ).hexdigest()
    deleted = []
    s3 = SimpleNamespace(delete_object=lambda **kw: deleted.append(kw["Key"]))
    place = SimpleNamespace(blob_bucket="tico-files", blob_prefix="acme")
    blobs = SimpleNamespace(
        directory=tmp_path,
        key=Blobs.key,
        s3_key=lambda d, settings=None: "acme/" + Blobs.key(d),
        settings=place,
        _sources=None,
        _s3=s3,
        _earlier=[],
        _write_lock=threading.Lock(),
        edge={"location": "tico-files/acme"},
        visual_ancestors=ancestors,
        _edge_seen={},
    )
    current = tico_storage._visual(digest, "page", ancestors)[0]
    Blobs.purge(blobs, digest, "page")
    assert deleted == [
        f"acme/blobs/{digest[:2]}/{digest}",
        "acme" + current,
        f"acme/visuals/{old[:2]}/{old}",
        *("acme" + tico_storage._visual(digest, "page", ancestors, kit)[0] for kit in V.KITS),
        *(
            "acme" + tico_storage._visual(digest, "page", ancestors, kit, prev)[0]
            for prev in (3, 4)
            for kit in (None, *V.KITS)
        ),
    ]
    deleted.clear()
    Blobs.purge(blobs, digest, "svg")
    assert deleted == [f"acme/blobs/{digest[:2]}/{digest}", "acme" + tico_storage._visual(digest, "svg", ancestors)[0]]


def test_a_new_height_reporter_gives_every_published_page_a_new_hosted_copy():
    """A page's hosted copy holds the reporter it was made with, and a copy already held is served as it is. So a
    reporter that changes what a page shows (the dark default) needs a new copy number: each page's copy then gets a
    new name, is made again with the reporter of now on its next view, and the old copy goes when the page is purged."""
    digest, ancestors = "ef" * 32, ["'self'", "https://tico.acme.example"]
    reporter = hashlib.sha256(V.REPORTER.encode()).hexdigest()[:16]
    assert (reporter, tico_storage.VISUAL_COPY["page"]) == ("40edbf76759a4e1d", 5), (
        "the height reporter changed: raise VISUAL_COPY['page'], add the old number to EARLIER_PAGE_COPIES "
        "and set the reporter's hash here"
    )
    for prev in (3, 4):
        for kit in (None, *V.KITS):
            now = tico_storage._visual(digest, "page", ancestors, kit)[0]
            before = tico_storage._visual(digest, "page", ancestors, kit, prev)[0]
            assert now != before
            assert before in tico_storage.visual_paths(digest, "page", ancestors)


def test_a_local_install_may_frame_pages_from_either_loopback_spelling(api):
    """A local install's address is http://127.0.0.1:8765, and the same app opens at localhost:8765 (or the desktop
    app is pointed there): the copy's ancestors slot names both, and the edge accepts both (docs/files.md)."""
    from dataclasses import replace

    settings = api.app.state.store.settings
    for own, twin in (
        ("http://127.0.0.1:8765", "http://localhost:8765"),
        ("http://localhost:8877", "http://127.0.0.1:8877"),
    ):
        found = V.ancestors(replace(settings, public_url=own, cors_origins=()))
        assert found == ["'self'", own, twin] and all(tico_storage.ANCESTOR.match(x) for x in found)
    assert V.ancestors(replace(settings, public_url="https://tico.acme.example", cors_origins=())) == [
        "'self'",
        "https://tico.acme.example",
    ]


def test_an_edge_link_is_accepted_by_an_edge_whose_clock_is_a_little_behind(api, tico):
    """The edge refuses an expiry more than 300 seconds ahead of its own clock (infra/files-edge/request.js): a link
    from a server whose clock runs a minute ahead must still open."""
    made, hq, sync = tico
    sync(on())
    found = api.app.state.blobs.edge
    now = int(time.time())
    link = tico_storage._signed(found, "/visuals/ab/ab" + "0" * 62, now=now + 59)
    expiry = int(dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(link).query))["e"])
    assert now < expiry <= now + 300
