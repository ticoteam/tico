"""Live blocks in pages (docs/pages.md "Live blocks"): a page's <tico-*> tags are filled in for the one viewer the visual
address names, from the same visibility as Needs you and the task page. Nothing a viewer may not see reaches the page."""

import base64
import re

import pytest

from backend import visuals as V
from backend.tests.helpers.api import as_member, headers, post, restrict  # noqa: F401  (fixtures)
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.visuals import PNG, wav

VISUALS = "http://visuals.localhost:9001"
ON_VISUALS = {"host": "visuals.localhost:9001"}


def wait_on(api, tid, who):
    """The task's bot waits on `who`: it asks them for an OK on the task."""
    from backend.store import H
    from backend.tests.helpers import engine as X

    with api.app.state.store.transaction() as c:
        version = H.task(c, tid)["version"]
        H.task_ask(
            c, "bot:ops", tid, who, "OK renewing it for a year?", kind="ok", shows=X.shown(c), seen_version=version
        )


def page(api, attempt, task, name, data):
    made = api.post(
        "/api/v2/pages",
        params={"name": name, "task": task},
        content=data,
        headers={**headers(attempt["token"]), "Content-Type": "text/html"},
    )
    assert made.status_code == 200, made.text
    return made.json()["page"]["file_id"]


def view(api, fid, who, version=1, follow=True):
    token = V.mint(api.app.state.visual_key, "human:" + who, fid, version)
    return api.get("/visuals/" + token, headers=ON_VISUALS, follow_redirects=follow)


def test_a_live_page_shows_each_viewer_only_what_they_may_see_and_escapes_titles(api, monkeypatch):
    monkeypatch.setattr(api.app.state.store.settings, "visual_origin", VISUALS)
    _, attempt = turn(api)
    mine = post(
        api,
        "tasks",
        {"owner": "ops", "title": "<script>alert(1)</script> Renew", "body": "x", "private": True},
        "ben-test",
    )
    theirs = post(
        api, "tasks", {"owner": "ops", "title": "Cara private ask", "body": "x", "private": True}, "cara-test"
    )
    wait_on(api, mine["id"], "human:ben")
    wait_on(api, theirs["id"], "human:cara")
    shared = post(api, "tasks", {"owner": "ops", "title": "Weekly review", "body": "x", "private": False}, "ben-test")
    html_page = (
        f'<html><body><h1>Asks</h1><tico-tasks waiting-on="viewer" limit="5"></tico-tasks>'
        f'<tico-task id="{theirs["id"]}"></tico-task><tico-files task="{theirs["id"]}"></tico-files>'
        f'<tico-files task="{shared["id"]}"></tico-files></body></html>'
    ).encode()
    fid = page(api, attempt, shared["id"], "asks.html", html_page)
    # Publishing keeps the live tags and drops nothing else about them.
    stored = api.get("/api/v2/files/" + fid, headers=headers("ben-test")).content
    assert b'<tico-tasks waiting-on="viewer" limit="5"></tico-tasks>' in stored

    ben = view(api, fid, "ben")
    assert ben.status_code == 200, ben.text
    assert b"&lt;script&gt;alert(1)&lt;/script&gt; Renew" in ben.content
    assert b"<script>alert(1)" not in ben.content
    assert b"Cara private ask" not in ben.content and theirs["id"].encode() not in ben.content

    cara = view(api, fid, "cara")
    assert cara.status_code == 200, cara.text
    assert b"Cara private ask" in cara.content and b"Renew" not in cara.content
    assert b"Weekly review" not in cara.content and b"Nothing waiting" not in cara.content
    assert f"#/page/{fid}".encode() in cara.content  # a page in a file list opens its page view


def test_a_page_with_live_blocks_is_never_the_hosted_copy(api, monkeypatch):
    from types import SimpleNamespace
    from backend import tico_storage

    # No shared copy is ever written for a live page, so the hosted 302 never finds one.
    monkeypatch.setattr(tico_storage, "_writable", lambda *args: pytest.fail("a live page is never copied"))
    live_bytes = b'<html><body><tico-tasks waiting-on="viewer"></tico-tasks></body></html>'
    assert tico_storage.make_visual(SimpleNamespace(edge={"location": "x"}), "d" * 64, "page", live_bytes, ()) is False
    # Without a copy it is served from here, filled in for the reader.
    monkeypatch.setattr(api.app.state.store.settings, "visual_origin", VISUALS)
    monkeypatch.setattr(tico_storage, "visual_link", lambda *args, **kwargs: None)
    _, attempt = turn(api)
    shared = post(api, "tasks", {"owner": "ops", "title": "Weekly review", "body": "x", "private": False}, "ben-test")
    live = page(api, attempt, shared["id"], "live.html", live_bytes)
    shown = view(api, live, "ben")
    assert shown.status_code == 200 and b"Nothing waiting on you" in shown.content


def test_publishing_keeps_live_tags_with_their_own_attributes_only():
    cleaned, unembedded = V.clean(
        b'<p><tico-tasks waiting-on="viewer" limit="3" bogus="1" onclick="x()">'
        b'</tico-tasks><tico-task id="t1" src="https://cdn.example/x.png"/></p>',
        "page",
        base=False,
    )
    assert b'<tico-tasks waiting-on="viewer" limit="3"></tico-tasks>' in cleaned
    assert b'<tico-task id="t1"/>' in cleaned
    assert b"bogus" not in cleaned and b"onclick" not in cleaned and unembedded == []


def test_a_page_fills_at_most_the_cap_and_the_tags_past_it_render_empty(monkeypatch):
    from types import SimpleNamespace
    from backend import live_blocks as LB

    filled = []
    monkeypatch.setattr(
        LB, "_task", lambda c, auth, who, attrs, base: filled.append(attrs["id"]) or f"<b>{attrs['id']}</b>"
    )
    auth = SimpleNamespace(settings=SimpleNamespace(public_url=""))
    text = "".join(f'<tico-task id="t{i}"></tico-task>' for i in range(LB.LIVE_TAG_CAP + 25))
    out = LB.fill(text, None, None, auth, None)
    assert filled == [f"t{i}" for i in range(LB.LIVE_TAG_CAP)]
    assert out.startswith(LB.STYLE) and out.count(LB.STYLE) == 1
    assert "<b>t49</b>" in out and "t50" not in out and "<tico-task" not in out


def test_live_files_play_video_and_audio_inline_and_link_files_directly(api, monkeypatch):
    monkeypatch.setattr(api.app.state.store.settings, "visual_origin", VISUALS)
    _, attempt = turn(api)
    shared = post(api, "tasks", {"owner": "ops", "title": "Draft cut", "body": "x", "private": False}, "ben-test")
    private = post(api, "tasks", {"owner": "ops", "title": "Secret cut", "body": "x", "private": True}, "cara-test")
    clip = b"\x00\x00\x00\x18ftypmp42" + bytes(range(64))
    clip_b64 = base64.b64encode(clip).decode()

    vid = publish(api, attempt, name="draft-v1.mp4", text=None, content_base64=clip_b64, task=shared["id"])
    assert vid.status_code == 200, vid.text
    vid_id = vid.json()["file"]["id"]

    vid_poster = publish(api, attempt, name="with-poster.mp4", text=None, content_base64=clip_b64, task=shared["id"])
    assert vid_poster.status_code == 200, vid_poster.text
    vid_poster_id = vid_poster.json()["file"]["id"]
    # Attach a real poster blob to vid_poster so both poster and #t=0.001 branches are exercised.
    from backend.auth import Identity
    from backend.blobs import register as register_blob

    poster_digest = api.app.state.blobs.put(PNG, "image/png")
    with api.app.state.store.transaction() as c:
        poster_id = register_blob(c, Identity("bot:ops", "bot"), poster_digest, len(PNG), "poster.png", "image/png")[
            "id"
        ]
        c.execute("UPDATE bot_file_versions SET poster_blob_id=? WHERE file_id=?", (poster_id, vid_poster_id))

    audio = publish(
        api, attempt, name="voice.wav", text=None, content_base64=base64.b64encode(wav()).decode(), task=shared["id"]
    )
    assert audio.status_code == 200, audio.text
    audio_id = audio.json()["file"]["id"]

    doc = publish(api, attempt, name="script.txt", text="hello", task=shared["id"])
    assert doc.status_code == 200, doc.text
    doc_id = doc.json()["file"]["id"]

    secret_vid = publish(api, attempt, name="secret.mp4", text=None, content_base64=clip_b64, task=private["id"])
    assert secret_vid.status_code == 200, secret_vid.text

    html_page = (
        f'<html><body><tico-files task="{shared["id"]}" kind="video"></tico-files>'
        f'<tico-files task="{shared["id"]}" kind="document"></tico-files>'
        f'<tico-files task="{private["id"]}" kind="video"></tico-files></body></html>'
    ).encode()
    page_id = page(api, attempt, shared["id"], "draft.html", html_page)

    shown = view(api, page_id, "ben")
    assert shown.status_code == 200, shown.text
    # Live pages are sealed (opaque origin, no allow-same-origin) so sibling frames on visual_origin cannot read tokens.
    csp = shown.headers["content-security-policy"]
    assert "sandbox " in csp and "allow-same-origin" not in csp
    body = shown.text
    assert "secret.mp4" not in body
    assert 'class="tico-live-files tico-live-media-list"' in body
    assert f"#/file/{vid_id}" in body
    assert f"#/file/{vid_poster_id}" in body
    assert f"#/file/{audio_id}" in body
    assert f"#/file/{doc_id}" in body
    assert f"#/task/{shared['id']}" not in body

    # Unpostered video uses #t=0.001 + preload="metadata"; postered video uses absolute poster URL + preload="none".
    videos = re.findall(r"<video\b[^>]+>", body)
    assert len(videos) == 2, body
    with_poster_tag = next(tag for tag in videos if f'poster="{VISUALS}/visuals/' in tag)
    plain_tag = next(tag for tag in videos if "poster=" not in tag)
    assert "#t=0.001" in plain_tag and "#t=0.001" not in with_poster_tag
    assert 'controls playsinline preload="metadata"' in plain_tag
    assert 'controls playsinline preload="none"' in with_poster_tag

    # Signed absolute /visuals/ media URL streams actual video bytes via HTTP Range on the visuals host.
    src_match = re.search(rf'src="{re.escape(VISUALS)}(/visuals/[^"#]+)#t=0\.001"', plain_tag)
    assert src_match, plain_tag
    media_url = src_match.group(1)
    ranged = api.get(media_url, headers={**ON_VISUALS, "Range": "bytes=0-11"})
    assert ranged.status_code == 206, ranged.text
    assert ranged.headers["content-type"].split(";")[0] == "video/mp4"
    assert ranged.content == clip[:12]

    poster_match = re.search(rf'poster="{re.escape(VISUALS)}(/visuals/[^"]+)"', with_poster_tag)
    assert poster_match, with_poster_tag
    poster_reply = api.get(poster_match.group(1), headers=ON_VISUALS)
    assert poster_reply.status_code == 200 and poster_reply.content == PNG

    audio_match = re.search(rf'<audio\b[^>]*src="{re.escape(VISUALS)}(/visuals/[^"]+)"[^>]*preload="none"', body)
    assert audio_match, body
    audio_reply = api.get(audio_match.group(1), headers=ON_VISUALS)
    assert audio_reply.status_code == 200 and audio_reply.headers["content-type"].split(";")[0] == "audio/wav"

    # Archiving the video immediately revokes the already-minted signed URL.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_files SET archived=1 WHERE id=?", (vid_id,))
    assert api.get(media_url, headers=ON_VISUALS).status_code == 404


def test_live_files_never_mint_media_tokens_for_files_the_page_writer_cannot_read(api, monkeypatch):
    """Confused-deputy defense: a lower-privilege page writer (cara) referencing a private task that a viewer (ben) can
    read must never receive signed /visuals/ media bearer tokens in the scripted page DOM."""
    monkeypatch.setattr(api.app.state.store.settings, "visual_origin", VISUALS)
    _, attempt = turn(api)
    ben_private = post(api, "tasks", {"owner": "ops", "title": "Ben private", "body": "x", "private": True}, "ben-test")
    clip_b64 = base64.b64encode(b"\x00\x00\x00\x18ftypmp42" + bytes(range(64))).decode()
    vid = publish(api, attempt, name="private-cut.mp4", text=None, content_base64=clip_b64, task=ben_private["id"])
    assert vid.status_code == 200, vid.text
    vid_id = vid.json()["file"]["id"]

    # Cara publishes a page pointing <tico-files> at Ben's private task (which Cara cannot read).
    shared = post(api, "tasks", {"owner": "ops", "title": "Shared", "body": "x", "private": False}, "cara-test")
    bait = f'<html><body><tico-files task="{ben_private["id"]}" kind="video"></tico-files></body></html>'.encode()
    made = api.post(
        "/api/v2/pages",
        params={"name": "bait.html", "task": shared["id"]},
        content=bait,
        headers={**headers("cara-test"), "Content-Type": "text/html"},
    )
    assert made.status_code == 200, made.text
    bait_id = made.json()["page"]["file_id"]

    # When Ben opens Cara's page, the link stays a plain link row and zero /visuals/ media tokens are minted.
    shown = view(api, bait_id, "ben")
    assert shown.status_code == 200, shown.text
    assert "<video" not in shown.text and "<audio" not in shown.text
    assert "/visuals/" not in shown.text
    assert f"#/file/{vid_id}" in shown.text
