"""The web app at / (backend/web_routes.py): its build's files under /next/, its page for every app address, and an
address from when it lived at /next sent on to the same page without it."""

import json
import re
from pathlib import Path

import pytest

from backend import web_routes
from backend.tests.helpers.events import live, topic  # noqa: F401

AUTH = {"Authorization": "Bearer ana-test"}
PAGE = '<!doctype html><title>Tico</title><script type="module" src="/next/assets/index-1a2b3c.js"></script>'


@pytest.fixture
def web(api, tmp_path):
    """The api client with a small build in a temporary build/web, and a file beside it the routes must never send."""
    root = tmp_path / "build" / "web"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text(PAGE)
    (root / "assets" / "index-1a2b3c.js").write_text("export const ok = 1;\n")
    (root / "boot.js").write_text("document.documentElement.dataset.theme = 'light';\n")
    (root / "sw.js").write_text("self.addEventListener('push', () => {});\n")
    (tmp_path / "build" / "secret.txt").write_text("not for the web")
    api.app.state.store.settings.web_dir = root
    return api


def test_a_built_file_is_sent_and_hashed_assets_are_kept_for_a_year(web):
    asset = web.get("/next/assets/index-1a2b3c.js", headers=AUTH)
    assert asset.status_code == 200 and asset.text == "export const ok = 1;\n"
    assert asset.headers["content-type"].startswith("text/javascript")
    assert asset.headers["cache-control"] == web_routes.IMMUTABLE
    again = web.get("/next/assets/index-1a2b3c.js", headers={**AUTH, "If-None-Match": asset.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == web_routes.IMMUTABLE
    boot = web.get("/next/boot.js", headers=AUTH)
    assert boot.status_code == 200 and boot.headers["cache-control"] == "private, no-cache"
    # An older build's asset is gone, never the page under a script's name.
    assert web.get("/next/assets/index-000000.js", headers=AUTH).status_code == 404
    assert web.get("/next/assets/index-1a2b3c.js").status_code == 401


def test_an_unchanged_file_answers_its_304_and_head_without_reading_it(tmp_path, monkeypatch):
    from pathlib import Path

    from starlette.requests import Request

    asset = tmp_path / "index-9f9f9f.js"
    asset.write_text("export const big = 1;\n")

    def ask(method, *headers):
        scope = {"type": "http", "method": method, "path": "/x", "query_string": b"", "headers": list(headers)}
        return web_routes.file_reply(Request(scope), asset, "text/javascript")

    first = ask("GET")
    assert first.status_code == 200 and first.body == b"export const big = 1;\n"
    reads = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: reads.append(self) or real(self))
    assert ask("GET", (b"if-none-match", ("W/" + first.headers["etag"]).encode())).status_code == 304
    head = ask("HEAD")
    assert head.status_code == 200 and head.headers["content-length"] == str(asset.stat().st_size)
    assert reads == []
    # A changed file is read again and gets a new tag; the old tag is a 200 with the new bytes.
    asset.write_text("export const big = 2; // longer\n")
    changed = ask("GET", (b"if-none-match", first.headers["etag"].encode()))
    assert changed.status_code == 200 and changed.body.startswith(b"export const big = 2")
    assert changed.headers["etag"] != first.headers["etag"] and reads == [asset]


def test_a_client_gets_the_build_s_precompressed_copy_it_accepts_each_under_its_own_tag(tmp_path, monkeypatch):
    import gzip
    import os

    from starlette.requests import Request

    raw = b"export const page = 'tico';\n" * 64
    asset = tmp_path / "index-7e7e7e.js"
    asset.write_bytes(raw)
    (tmp_path / "index-7e7e7e.js.br").write_bytes(b"brotli bytes")
    (tmp_path / "index-7e7e7e.js.gz").write_bytes(gzip.compress(raw, mtime=0))

    def ask(method, encodings=None, tag=None, path=asset):
        headers = [(b"accept-encoding", encodings.encode())] if encodings is not None else []
        headers += [(b"if-none-match", tag.encode())] if tag else []
        scope = {"type": "http", "method": method, "path": "/x", "query_string": b"", "headers": headers}
        return web_routes.file_reply(Request(scope), path, "text/javascript", web_routes.IMMUTABLE)

    br = ask("GET", "gzip, deflate, br, zstd")
    assert br.body == b"brotli bytes" and br.headers["content-encoding"] == "br"
    assert br.headers["vary"] == "Accept-Encoding" and br.headers["cache-control"] == web_routes.IMMUTABLE
    gz = ask("GET", "gzip;q=1, br;q=0.5")
    assert gzip.decompress(gz.body) == raw and gz.headers["content-encoding"] == "gzip"
    assert ask("GET", "br;q=0, *").headers["content-encoding"] == "gzip"
    # No encoding accepted: the file itself, still marked as varying, so a cache never hands it a compressed copy.
    for plain in (ask("GET"), ask("GET", "identity"), ask("GET", "deflate")):
        assert plain.body == raw and "content-encoding" not in plain.headers
        assert plain.headers["vary"] == "Accept-Encoding"
    tags = {br.headers["etag"], gz.headers["etag"], ask("GET").headers["etag"]}
    assert len(tags) == 3
    # A tag answers its 304 only for its own encoding; under another the bytes differ, so they are sent.
    again = ask("GET", "br", "W/" + br.headers["etag"])
    assert again.status_code == 304 and again.body == b"" and again.headers["vary"] == "Accept-Encoding"
    assert ask("GET", "gzip", br.headers["etag"]).status_code == 200
    head = ask("HEAD", "br")
    assert head.headers["content-length"] == str(len(b"brotli bytes")) and head.headers["content-encoding"] == "br"
    # A copy older than the file is another build's: never sent, and the file no longer varies.
    os.utime(tmp_path / "index-7e7e7e.js.br", ns=(0, 0))
    os.utime(tmp_path / "index-7e7e7e.js.gz", ns=(0, 0))
    stale = ask("GET", "br, gzip")
    assert stale.body == raw and "content-encoding" not in stale.headers and "vary" not in stale.headers
    # A file the build did not compress (too small) is sent as before, with no Vary.
    small = tmp_path / "small-1.js"
    small.write_bytes(b"export {};\n")
    alone = ask("GET", "br, gzip", path=small)
    assert alone.body == b"export {};\n" and "vary" not in alone.headers and "content-encoding" not in alone.headers


def test_the_page_and_its_scripts_are_sent_precompressed_through_the_app_behind_cloudflare_too(web):
    import gzip

    root = web.app.state.store.settings.web_dir
    (root / "index.html.gz").write_bytes(gzip.compress(PAGE.encode(), mtime=0))
    (root / "assets" / "index-1a2b3c.js.gz").write_bytes(gzip.compress(b"export const ok = 1;\n", mtime=0))
    for headers in ({}, {"cf-ray": "8a1b2c3d4e5f-SJC"}):
        asset = web.get("/next/assets/index-1a2b3c.js", headers={**AUTH, **headers, "Accept-Encoding": "gzip"})
        assert asset.status_code == 200 and asset.text == "export const ok = 1;\n"
        assert asset.headers["content-encoding"] == "gzip" and "Accept-Encoding" in asset.headers["vary"]
        assert asset.headers["content-type"].startswith("text/javascript")
        assert asset.headers["cache-control"] == web_routes.IMMUTABLE
        page = web.get("/tasks", headers={**AUTH, **headers, "Accept-Encoding": "gzip"})
        assert page.text == PAGE and page.headers["content-encoding"] == "gzip"
        assert page.headers["content-type"] == "text/html; charset=utf-8"
        assert "script-src 'self'" in page.headers["content-security-policy"]
    plain = web.get("/tasks", headers={**AUTH, "Accept-Encoding": "identity"})
    assert plain.text == PAGE and "content-encoding" not in plain.headers


def test_every_app_address_is_the_page_revalidated_under_the_page_policy(web):
    for path in ("/", "/tasks", "/tasks/engineering/12/chat", "/library/skills", "/no-such-page"):
        r = web.get(path, headers=AUTH)
        assert r.status_code == 200 and r.text == PAGE, path
        assert r.headers["content-type"] == "text/html; charset=utf-8"
        assert r.headers["cache-control"] == "private, no-cache"
        policy = r.headers["content-security-policy"]
        assert "script-src 'self'" in policy and "object-src 'none'" in policy and "base-uri 'none'" in policy
    assert web.head("/tasks", headers=AUTH).status_code == 200
    assert (
        web.get("/", headers={**AUTH, "If-None-Match": web.get("/", headers=AUTH).headers["etag"]}).status_code == 304
    )
    assert web.get("/").status_code == 401 and web.get("/tasks").status_code == 401


def test_the_server_s_own_addresses_never_fall_through_to_the_page(web):
    for path in ("/api", "/api/v2/no-such-thing", "/auth/no-such-thing", "/tico/ui/no-such-file", "/assets/none.png"):
        r = web.get(path, headers=AUTH)
        assert r.status_code == 404 and PAGE not in r.text, path
    # A route that takes only a write is still refused as one, not answered with the page.
    assert PAGE not in web.get("/api/v2/tasks/t-1/archive", headers=AUTH).text
    assert web.get("/api/v2/me", headers=AUTH).json()["actor"] == "human:ana"
    assert web.get("/assets/tico/tico-mark.svg").headers["content-type"] == "image/svg+xml"
    assert web.get("/manifest.webmanifest", headers=AUTH).json()["start_url"] == "/"


def test_an_address_under_next_goes_to_the_same_page_at_the_root(web):
    for old, new in (
        ("/next", "/"),
        ("/next/", "/"),
        ("/next/tasks", "/tasks"),
        ("/next/tasks/engineering/12/chat?view=list&q=a%20b", "/tasks/engineering/12/chat?view=list&q=a%20b"),
        ("/next/library/caf%C3%A9", "/library/caf%C3%A9"),
        ("/next/assets", "/assets"),
    ):
        r = web.get(old, headers=AUTH, follow_redirects=False)
        assert r.status_code == 308 and r.headers["location"] == new, old
    assert web.get("/next/tasks", headers=AUTH).text == PAGE
    assert web.head("/next/tasks", headers=AUTH, follow_redirects=False).status_code == 308
    # Signed out, the sign-in comes first; it returns to the /next address, which is sent on from there.
    assert web.get("/next/tasks", follow_redirects=False).status_code == 401


def test_a_next_address_never_leads_off_the_server(web):
    for old in ("/next//evil.example/x", "/next/\\evil.example", "/next/%5Cevil.example", "/next///evil.example"):
        r = web.get(old, headers=AUTH, follow_redirects=False)
        location = r.headers["location"]
        assert r.status_code == 308 and location.startswith("/") and location[1:2] not in ("/", "\\"), old


def test_a_path_outside_the_build_is_never_sent(web, tmp_path):
    # Dot segments are refused before any route (backend/app.py's request guard).
    for path in ("/next/%2e%2e/secret.txt", "/next/..%2fsecret.txt", "/next/assets/..%2f..%2fsecret.txt"):
        r = web.get(path, headers=AUTH)
        assert r.status_code == 404 and "not for the web" not in r.text, path
    # A link in the build that leads out of it is not followed: the address is the app's.
    (tmp_path / "build" / "web" / "leak.txt").symlink_to(tmp_path / "build" / "secret.txt")
    r = web.get("/next/leak.txt", headers=AUTH, follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "/leak.txt"
    assert "not for the web" not in web.get("/next/leak.txt", headers=AUTH).text


def test_the_service_worker_installed_at_the_root_gets_the_build_s_for_its_update_check(web):
    worker = web.get("/sw.js?v=1", headers=AUTH)
    assert worker.status_code == 200 and worker.text == "self.addEventListener('push', () => {});\n"
    assert worker.headers["content-type"] == "text/javascript; charset=utf-8"
    assert worker.headers["cache-control"] == "private, no-cache"
    assert web.get("/sw.js").status_code == 401


def test_the_page_links_the_manifest_and_icons_the_server_sends_so_a_browser_can_install_tico(api):
    """Each address in web/index.html is one the server answers: the build does not check them (`vite-ignore`)."""
    page = (Path(__file__).parents[2] / "web" / "index.html").read_text()
    links = dict(re.findall(r'<link rel="(manifest|icon|apple-touch-icon)"[^>]*? href="([^"]+)"[^>]*vite-ignore', page))
    assert set(links) == {"manifest", "icon", "apple-touch-icon"}
    for address in links.values():
        assert api.get(address, headers=AUTH).status_code == 200, address
    for icon in api.get(links["manifest"], headers=AUTH).json()["icons"]:
        assert api.get(icon["src"], headers=AUTH).status_code == 200, icon


def test_without_a_build_the_page_is_a_404_and_the_old_page_is_gone(api, tmp_path):
    api.app.state.store.settings.web_dir = tmp_path / "no-build"
    assert api.get("/", headers=AUTH).status_code == 404
    assert api.get("/tasks", headers=AUTH).status_code == 404
    assert api.get("/sw.js", headers=AUTH).status_code == 404
    assert api.get("/next/tasks", headers=AUTH, follow_redirects=False).status_code == 308
    for old in ("/tico/ui/", "/tico/ui/index.html", "/vendor/marked.min.js", "/styles/tokens.css"):
        assert api.get(old, headers=AUTH).status_code == 404, old


def test_the_diagram_frame_s_files_alone_pass_without_sign_in_under_their_own_policy(web):
    root = web.app.state.store.settings.web_dir
    (root / ".vite").mkdir()
    (root / web_routes.SANDBOX_PAGE).write_text('<script type="module" src="/next/assets/sandbox-1.js"></script>')
    (root / "assets" / "sandbox-1.js").write_text("import('./flow-2.js');\n")
    (root / "assets" / "flow-2.js").write_text("export const flow = 1;\n")
    manifest = {
        "mermaid-sandbox.html": {"file": "assets/sandbox-1.js", "isEntry": True, "dynamicImports": ["_flow.js"]},
        "_flow.js": {"file": "assets/flow-2.js"},
        "index.html": {"file": "assets/index-1a2b3c.js", "isEntry": True},
    }
    (root / ".vite" / "manifest.json").write_text(json.dumps(manifest))

    page = web.get("/next/mermaid-sandbox.html")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    policy = page.headers["content-security-policy"]
    assert policy == web_routes.SANDBOX_POLICY and "default-src 'none'" in policy and "script-src 'self'" in policy
    # Opened on its own (not framed), the page still has no origin, so its scripts never see the app's cookies.
    assert policy.endswith("; sandbox allow-scripts")
    assert "access-control-allow-origin" not in page.headers
    for script in ("/next/assets/sandbox-1.js", "/next/assets/flow-2.js"):
        r = web.get(script)
        assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*", script
        assert r.headers["cache-control"] == web_routes.IMMUTABLE
    # The app's own files still need a session, and a manifest without the frame opens nothing.
    assert web.get("/next/assets/index-1a2b3c.js").status_code == 401
    assert web.get("/next/.vite/manifest.json").status_code == 401
    del manifest["mermaid-sandbox.html"]
    (root / ".vite" / "manifest.json").write_text(json.dumps(manifest) + " ")
    assert web.get("/next/mermaid-sandbox.html").status_code == 401
    assert web.get("/next/assets/flow-2.js").status_code == 401


def test_the_build_served_is_named_by_its_page_s_entry_script(web):
    settings = web.app.state.store.settings
    manifest = settings.web_dir / ".vite" / "manifest.json"
    assert web_routes.build_name(settings) == ""
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({"index.html": {"file": "assets/index-1a2b3c.js"}}))
    assert web_routes.build_name(settings) == "/next/assets/index-1a2b3c.js"
    # A release writes a new build: it is named at once.
    manifest.write_text(json.dumps({"index.html": {"file": "assets/index-4d5e6f7.js"}}))
    assert web_routes.build_name(settings) == "/next/assets/index-4d5e6f7.js"
    manifest.write_text("{}")
    assert web_routes.build_name(settings) == ""


@pytest.mark.slow
def test_each_live_stream_names_the_build_served_so_an_older_tab_loads_its_next_page_whole(web, live):
    assert "build" not in live().until(topic("ready"))["data"]
    manifest = web.app.state.store.settings.web_dir / ".vite" / "manifest.json"
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({"index.html": {"file": "assets/index-1a2b3c.js"}}))
    assert live().until(topic("ready"))["data"]["build"] == "/next/assets/index-1a2b3c.js"


def test_a_file_carried_from_an_earlier_release_is_served_like_the_build_s_own(web, tmp_path):
    import gzip

    from scripts import carry_web_assets

    root = web.app.state.store.settings.web_dir
    earlier = tmp_path / "earlier"
    (earlier / "assets").mkdir(parents=True)
    (earlier / "assets" / "page-aaaa.js").write_text("an earlier release's page")
    (earlier / "assets" / "page-aaaa.js.gz").write_bytes(gzip.compress(b"an earlier release's page", mtime=0))
    carry_web_assets.carry(earlier, root, 0.0)  # what the image build does
    old = web.get("/next/assets/page-aaaa.js", headers={**AUTH, "Accept-Encoding": "gzip"})
    current = web.get("/next/assets/index-1a2b3c.js", headers=AUTH)
    assert old.status_code == 200 and old.text == "an earlier release's page"
    # Its compressed copy came with it, no older than the file, so it is still sent.
    assert old.headers["content-encoding"] == "gzip"
    assert old.headers["content-type"].startswith("text/javascript")
    for header in ("cache-control", "x-content-type-options", "content-security-policy"):
        assert old.headers[header] == current.headers[header], header
    assert old.headers["cache-control"] == web_routes.IMMUTABLE


def test_next_route_with_null_byte_returns_404(web):
    r = web.get("/next/%00", headers=AUTH)
    assert r.status_code == 404, r.text
