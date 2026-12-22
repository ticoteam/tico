"""Visuals in replies (Dev 245, Visual replies 1/4): what may show inline, the SVG clean-up done when a visual is
attached, and the signed, cookie-free address a visual is shown from. A page runs as its author wrote it (`policy`).

A visual is a normal versioned file on its task or conversation. A message stores the file, the version it was posted
with and a title (backend/app.py attach_visuals). Readers get a fresh `src` on /visuals/<token>: the token names the
reader, the file, the version and an expiry, and every request on it (each range request too) checks again that the
reader can still open the file. Nothing on that route reads or sets the app's cookies."""

from fastapi import Request

from contextlib import contextmanager
from dataclasses import dataclass
import base64
import errno
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import stat
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlsplit

from .live_blocks import LIVE_ATTRS, fill as fill_live, has_live
from . import api_routing
from .deps import Injected

if TYPE_CHECKING:
    from .blobs import Blobs
    from .files import Files

# What may show inline, by stored type; anything else, or bigger, is a normal file chip.
KINDS = {
    "image/png": "image",
    "image/jpeg": "image",
    "image/gif": "image",
    "image/webp": "image",
    "image/svg+xml": "svg",
    "text/html": "page",
    "video/mp4": "video",
    "video/webm": "video",
    "video/quicktime": "video",
    "video/x-m4v": "video",
    "audio/mpeg": "audio",
    "audio/mp4": "audio",
    "audio/x-m4a": "audio",
    "audio/wav": "audio",
    "audio/x-wav": "audio",
    "audio/wave": "audio",
    "audio/vnd.wave": "audio",
    "audio/ogg": "audio",
    "audio/aac": "audio",
}
# Python 3.15's mimetypes names .wav audio/vnd.wave, and a system's mime.types may say audio/x-wav or audio/wave;
# browsers know audio/wav. A type the server picks is stored as the common name, and versions already stored under
# another still show inline (KINDS above).
ALIASES = {"audio/vnd.wave": "audio/wav", "audio/x-wav": "audio/wav", "audio/wave": "audio/wav"}
MB = 1024 * 1024
# A page or SVG is read whole by the viewer (ui/app/viewer.ts caps it at 10 MB); video and audio stream by range.
LIMITS = {"image": 25 * MB, "svg": 10 * MB, "page": 10 * MB, "video": 2048 * MB, "audio": 2048 * MB}
MAGIC = {"image/png": (b"\x89PNG\r\n\x1a\n",), "image/jpeg": (b"\xff\xd8\xff",), "image/gif": (b"GIF87a", b"GIF89a")}
TITLE_MAX = 200
LIFE = 2 * 3600  # lead, Oct 19: two hours, every request re-checked


def stored_type(mime):
    """The type to store for a type the server guessed from a file name: the common name for an alias, else as is."""
    return ALIASES.get(mime, mime) if mime else mime


def kind_of(mime, size, head=b""):
    """The inline kind for a file version, or "file" (a chip). `head` is the first bytes, when known: a picture whose
    bytes are not that picture is a chip, never a card."""
    mime = (mime or "").split(";", 1)[0].strip().lower()
    kind = KINDS.get(mime)
    if not kind or size is None or size > LIMITS[kind]:
        return "file"
    if head and mime in MAGIC and not head.startswith(MAGIC[mime]):
        return "file"
    if head and mime == "image/webp" and not (head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
        return "file"
    return kind


# ---------------------------------------------------------------------------------------------- clean-up
# An SVG's clean-up; pages are no longer cleaned when shown (`policy`), though `clean` still takes one.
# Attributes that make a browser fetch something. A value that is not a data: URI (or an in-page #fragment) is
# removed and reported. Links (<a href>) are clicks, not loads: they stay and open in a new tab.
LOADS = {
    "src",
    "srcset",
    "poster",
    "background",
    "data",
    "action",
    "formaction",
    "codebase",
    "cite",
    "longdesc",
    "manifest",
    "ping",
    "lowsrc",
    "dynsrc",
    "archive",
    "imagesrcset",
}
DROPPED_TAGS = {"script", "iframe", "frame", "frameset", "object", "embed", "applet", "base", "noscript"}
# Of those, the ones whose whole subtree goes too. embed, frame and base are void: they have no end tag, so dropping
# one drops only that tag and the page after it stays.
SKIPPED_SUBTREES = DROPPED_TAGS - {"embed", "frame", "base"}
CSS_URL = re.compile(r"""url\(\s*(['"]?)(.*?)\1\s*\)""", re.I | re.S)
CSS_IMPORT = re.compile(r"""@import\s+(?:url\(\s*)?(['"]?)([^'")\s;]+)\1\s*\)?[^;]*;?""", re.I)
ATTR = re.compile(r"""(\s+)([^\s=/>"']+)(?:(\s*=\s*)("[^"]*"|'[^']*'|[^\s>"']+))?""")


def loads_nothing(value):
    value = html.unescape(value or "").strip()
    return not value or value.startswith("#") or value.lower().startswith("data:")


class _Cleaner(HTMLParser):
    def __init__(self, base_target):
        super().__init__(convert_charrefs=False)
        # `skip`: the dropped containers still open, innermost last; content is dropped while any is open.
        self.out, self.unembedded, self.skip, self.style = [], [], [], 0
        self.base_target = base_target
        self.based = False
        self.case = {}  # SVG is XML: end tags keep their start tag's case

    def note(self, value):
        value = html.unescape(value).strip()
        if value and value not in self.unembedded:
            self.unembedded.append(value)

    def css(self, text):
        def imported(match):
            self.note(match.group(2))
            return ""

        def url(match):
            if loads_nothing(match.group(2)):
                return match.group(0)
            self.note(match.group(2))
            return "url()"

        return CSS_URL.sub(url, CSS_IMPORT.sub(imported, text))

    def srcset(self, value):
        """The candidates of a srcset that load nothing (HTML's own parsing: a URL runs to whitespace, so a data: URI
        keeps its comma; descriptors run to the next comma)."""
        text, at, kept = html.unescape(value), 0, []
        while at < len(text):
            while at < len(text) and (text[at].isspace() or text[at] == ","):
                at += 1
            start = at
            while at < len(text) and not text[at].isspace():
                at += 1
            url = text[start:at]
            descriptor = ""
            if url.endswith(","):
                url = url.rstrip(",")
            else:
                end = text.find(",", at)
                end = len(text) if end < 0 else end
                descriptor, at = text[at:end].strip(), end
            if not url:
                continue
            if loads_nothing(url):
                kept.append((url + " " + descriptor).strip())
            else:
                self.note(url)
        return ", ".join(kept)

    def tag(self, raw, name, closing):
        lowered = name.lower()
        if lowered in DROPPED_TAGS:
            if lowered == "base":
                for _, key, _, value in ATTR.findall(raw[len(name) + 1 :]):
                    if key.lower() == "href" and value and not loads_nothing(value.strip("\"'")):
                        self.note(value.strip("\"'"))
            elif not closing and lowered in SKIPPED_SUBTREES:
                self.skip.append(lowered)
            return
        if lowered == "meta" and re.search(r"http-equiv\s*=\s*['\"]?\s*refresh", raw, re.I):
            return
        if lowered in LIVE_ATTRS:
            # A live block keeps only its own attributes; the server fills it in for each viewer when it is shown.
            body = raw[len(name) + 1 :].rstrip()
            end = "/>" if body.endswith("/>") else ">"
            kept = "".join(
                f"{space}{key}{eq}{value}"
                for space, key, eq, value in ATTR.findall(body[: -len(end)])
                if key.lower() in LIVE_ATTRS[lowered]
            )
            self.out.append("<" + name + kept + end)
            return
        body = raw[len(name) + 1 :].rstrip()
        end = "/>" if body.endswith("/>") else ">"
        body = body[: -len(end)]
        attrs, rel_link = [], lowered == "link"
        rel = ""
        for _, key, _, value in ATTR.findall(body):
            if key.lower() == "rel" and value:
                rel = html.unescape(value.strip("\"'")).lower()
        for space, key, eq, value in ATTR.findall(body):
            k, bare = key.lower(), html.unescape(value[1:-1] if value[:1] in "\"'" and len(value) > 1 else value)
            local = k.rsplit(":", 1)[-1]
            if k.startswith("on"):
                continue  # event handlers never run here
            if lowered == "a" and local in ("target", "rel"):
                continue  # set below
            if local == "href" and lowered != "a":
                if not loads_nothing(bare):
                    self.note(bare)
                    continue
            elif local in ("srcset", "imagesrcset"):
                cleaned = self.srcset(bare)
                if not cleaned:
                    continue
                attrs.append(f'{space}{key}="{html.escape(cleaned, quote=True)}"')
                continue
            elif local in LOADS:
                if not loads_nothing(bare):
                    self.note(bare)
                    continue
            elif local == "style":
                cleaned = self.css(bare)
                if cleaned != bare:
                    attrs.append(f'{space}{key}="{html.escape(cleaned, quote=True)}"')
                    continue
            attrs.append(space + key + (eq + value if eq else ""))
        if rel_link and any(word in rel.split() for word in ("dns-prefetch", "preconnect", "prefetch", "prerender")):
            return
        if lowered == "a":
            # A link to a place in the page (its contents) stays in the page, over the page's <base target="_blank">.
            hrefs = [
                html.unescape(value.strip("\"'")) for _, key, _, value in ATTR.findall(body) if key.lower() == "href"
            ]
            inside = any(href.strip().startswith("#") for href in hrefs)
            attrs.append(' target="_self"' if inside else ' target="_blank" rel="noopener noreferrer"')
        self.case[lowered] = name
        self.out.append("<" + name + "".join(attrs) + end)
        if lowered == "head" and self.base_target and not self.based:
            self.out.append('<base target="_blank">')
            self.based = True
        if lowered == "style" and end == ">":
            self.style += 1

    def raw_name(self):
        text = self.get_starttag_text() or ""
        match = re.match(r"<([^\s/>]+)", text)
        return text, match.group(1) if match else ""

    def handle_starttag(self, tag, attrs):
        if self.skip:
            if tag in SKIPPED_SUBTREES:
                self.skip.append(tag)
            return
        text, name = self.raw_name()
        self.tag(text, name, False)

    def handle_startendtag(self, tag, attrs):
        if self.skip:
            return
        text, name = self.raw_name()
        self.tag(text, name, True)

    def handle_endtag(self, tag):
        if tag in DROPPED_TAGS:
            if tag in self.skip:  # closes it and anything left open inside it
                del self.skip[len(self.skip) - 1 - self.skip[::-1].index(tag) :]
            return
        if self.skip:
            return
        if tag == "style" and self.style:
            self.style -= 1
        self.out.append(f"</{self.case.get(tag, tag)}>")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(self.css(data) if self.style else data)

    def handle_entityref(self, name):
        if not self.skip:
            self.out.append(f"&{name};")

    def handle_charref(self, name):
        if not self.skip:
            self.out.append(f"&#{name};")

    def handle_comment(self, data):
        pass  # conditional comments can carry loads

    def handle_decl(self, decl):
        self.out.append(f"<!{decl}>")

    def handle_pi(self, data):
        if not self.skip:
            self.out.append(f"<?{data}>")

    def unknown_decl(self, data):
        if not self.skip:
            self.out.append(f"<![{data}]>")


def clean(data, kind, base=True):
    """(bytes, unembedded): a page or SVG with every reference that would load from somewhere else removed, and the
    list of those references, in order. Embedded data: URIs stay. Scripts, frames and event handlers are dropped (v1
    is static). A page's links open in a new tab, and it gets <base target="_blank">; a link to a place in the page (#id)
    stays in it."""
    text = data.decode("utf-8", errors="replace")
    cleaner = _Cleaner(base_target=base and kind == "page")
    cleaner.feed(text)
    cleaner.close()
    out = "".join(cleaner.out)
    if base and kind == "page" and not cleaner.based:
        out = '<base target="_blank">' + out
    return out.encode("utf-8"), cleaner.unembedded


def loading_references(data):
    """Every reference in a page or SVG that a browser would fetch: empty for a clean visual (spec test 3)."""
    return clean(data, "svg")[1]


# ---------------------------------------------------------------------------------------------- reporter
# The script added at the end of every visual page: it tells the frame around it how tall the page is. A frame
# laid out at zero width reports an inflated height the app cannot shrink back from, so it sends nothing until the
# page has a width and reports again on every resize (ui/tests/visual-reporter.cts runs the same file). It reports
# the content's own height when the content fits the frame, not scrollHeight, which never goes below the frame: a
# page measured once too tall (wrapped at a passing narrow width) could otherwise never come back down.
# It also marks the page's view. A card frame names its view in the fragment, which never reaches the server:
# `#tico-view=card&tico-size=small|medium|large`. The reporter sets `data-tico-view` ("card" or "full") and
# `data-tico-size` on <html> from it, and again on hashchange, so a page's own CSS can show a compact layout under
# `[data-tico-view=card]`. No fragment is the full view.
# Pages are dark by default: a page that colours or paints neither <html> nor <body> (no background colour or image)
# gets a dark background, and light text when <body>'s text is left black. A page whose <body> text is its own dark
# colour is made light instead (a white background), and one with its own background keeps its look. The view is
# marked first, so a card's CSS has taken effect when it then looks at the page's text: up to 300 visible elements
# with text of their own, of the first 3,000, leaving out text on a background of its own, in a link or in a page-kit
# tag. Text in the dark default's light colour, or at least 3:1 against the dark background, reads; below that it
# does not. When more characters do not read than do, the page is made light, its colours as written, so a light
# page's palette set on headings and cells (`h1{color:#1a1a1a}`) never sits dark on dark. A colour it cannot read is
# left out, and nothing it finds stops the rest of the script. It runs as the page's last script.
# Escape the page itself leaves unhandled is passed on (`ticoVisualKey`), so the large view around it closes as it does
# on Escape outside the page. It looks once the key's handlers have all run (a task later), so a handler the page
# adds after this script (a module script's) still wins.
REPORTER = Path(__file__).with_name("visual-reporter.js").read_text().strip()

# The page kit (backend/page-kit/<n>.js): display tags an agent's page may use to look like Tico. A new page version is
# pinned to KIT when it is stored (bot_file_versions.page_kit), and a version that uses a kit tag gets its pinned kit
# after the reporter, so a later kit never changes a page already published. Each released kit file stays as it is.
KIT = 1
KITS = {n: (Path(__file__).with_name("page-kit") / f"{n}.js").read_text().strip().encode() for n in range(1, KIT + 1)}
KIT_TAG = re.compile(rb"<tico-(?:stat|chart|table|list|badge)[\s/>]", re.I)


def kit_for(mime):
    """The page kit a new version of this type is pinned to: KIT for a page, else None."""
    return KIT if KINDS.get((mime or "").split(";", 1)[0].strip().lower()) == "page" else None


def with_reporter(data, kit=None):
    """A page as served: as written, then the height reporter, then its pinned kit when it uses a kit tag."""
    out = data + b"<script>" + REPORTER.encode() + b"</script>"
    if kit in KITS and KIT_TAG.search(data):
        out += b"<script>" + KITS[kit] + b"</script>"
    return out


# A page runs as its author wrote it: its scripts, inline handlers, forms, storage, popups, downloads, dialogs and loads
# from the web all work. What keeps it from the app is its host: it is only ever served from the visual address or the
# company's files address, both apart from the app's (check_origin), so same-origin gives it storage of its own, never
# the app's cookies or window. The edge's version 2 template is this same rule (infra/files-edge/response.js).
PAGE_SANDBOX = "allow-scripts allow-same-origin allow-forms allow-popups allow-popups-to-escape-sandbox allow-downloads allow-modals"
# An app version (backend/page_apps.py) is sealed: an opaque origin of its own, so a sibling page on the same host
# reaches neither its frame, its bridge port nor its storage. It keeps scripts and the network.
APP_SANDBOX = PAGE_SANDBOX.replace("allow-same-origin ", "")


def policy(kind, ancestors, sealed=False):
    frames = "frame-ancestors " + (" ".join(ancestors) or "'none'")
    if kind == "page":
        return "sandbox " + (APP_SANDBOX if sealed else PAGE_SANDBOX) + "; " + frames
    if kind == "svg":
        return (
            "default-src 'none'; img-src data:; font-src data:; style-src 'unsafe-inline' data:; "
            + frames
            + "; sandbox"
        )
    return "default-src 'none'; " + frames + "; sandbox"


# ---------------------------------------------------------------------------------------------- tokens
SECRET_FILE = "visual-secret"


def secret(settings):
    """The key that signs visual addresses: TICO_VISUAL_SECRET, else a file beside the database made on first use."""
    given = os.environ.get("TICO_VISUAL_SECRET", "").strip()
    if given:
        if len(given) < 32:
            raise RuntimeError("TICO_VISUAL_SECRET must be at least 32 characters")
        return given.encode()
    path = settings.db_path.parent / SECRET_FILE
    if not path.exists():
        # Written whole, then linked into place: a request that arrives meanwhile never reads a half-made file, and
        # of two first requests the second link loses and both use the one secret. A filesystem that cannot
        # hard-link falls back to an exclusive create, which can still show an empty file for a moment.
        value = secrets.token_hex(32)
        draft = path.with_name(f".{SECRET_FILE}-{secrets.token_hex(8)}")
        fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(value)
            try:
                os.link(draft, path)
            except FileExistsError:
                pass
            except OSError as exc:
                if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS):
                    raise
                try:
                    out = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    pass
                else:
                    with os.fdopen(out, "w") as handle:
                        handle.write(value)
        finally:
            draft.unlink()
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise RuntimeError(str(path) + " must be readable only by its owner (chmod 600)")
    value = path.read_text().strip()
    if len(value) < 32:
        raise RuntimeError(str(path) + " is too short; delete it to generate a new one")
    return value.encode()


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def mint(key, actor, fid, version, part="", now=None, *, task_actor=""):
    """A signed address for one reader, file version and part ("" or "poster"). Tokens are minted per hour bucket and
    live two hours, so the same reader gets the same address while more than half its life remains."""
    now = int(now if now is not None else time.time())
    expires = (now // (LIFE // 2) + 2) * (LIFE // 2)
    body = _b64(json.dumps([actor, fid, int(version), part, expires, task_actor], separators=(",", ":")).encode())
    return body + "." + _b64(hmac.new(key, body.encode(), hashlib.sha256).digest())


def read(key, token, now=None, *, principals=False):
    """(actor, file id, version, part) from a token this server signed that has not expired, else None."""
    try:
        body, mac = token.split(".", 1)
        if not hmac.compare_digest(_unb64(mac), hmac.new(key, body.encode(), hashlib.sha256).digest()):
            return None
        fields = json.loads(_unb64(body))
        actor, fid, version, part, expires = fields[:5]
        if len(fields) != 6:
            return None
        task_actor = fields[5]
        if not isinstance(task_actor, str):
            return None
    except (ValueError, TypeError):
        return None
    if int(now if now is not None else time.time()) >= int(expires):
        return None
    found = (str(actor), str(fid), int(version), str(part))
    return (*found, task_actor) if principals else found


def ancestors(settings):
    """The frame-ancestors sources of a visual's content policy: the visual address itself, the app's own address and
    its CORS origins (where the app's pages that frame it are). On a loopback address the other loopback spelling
    too: a local install opened at localhost instead of 127.0.0.1 (or the desktop app pointed at it) is the same app."""
    own = origin_of(settings.public_url)
    twin = {"127.0.0.1": "localhost", "localhost": "127.0.0.1"}.get(hostname(own))
    if twin:
        parts = urlsplit(own)
        twin = f"{parts.scheme}://{twin}" + (f":{parts.port}" if parts.port else "")
    return list(dict.fromkeys(["'self'", own, *([twin] if twin else []), *settings.cors_origins]))


def origin_of(url):
    parts = urlsplit(url or "")
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


def hostname(url):
    """The lowercase hostname of `url`, or "" when it has none. So https://Tico.example:443/ and http://tico.example:8443
    share one hostname: whatever the scheme or port, a browser sends that host's cookies to both."""
    return (urlsplit(url or "").hostname or "").lower()


def check_origin(settings):
    """A separate visual origin must really be separate: on the app's own hostname, in any scheme or with any port,
    visuals would sit next to its cookies, and a request there could not be told from one to the app. Such a setup
    stops the server; leaving TICO_VISUAL_ORIGIN unset gives the fallback instead. A value that is not a URL at all (a
    stray bracket, a port that is not a number) counts as unset, so visuals take the fallback (mode): like a missing
    setting, it never stops the server."""
    value = getattr(settings, "visual_origin", "")
    try:
        _ = urlsplit(value or "").port  # raises on a bad port
        visual = origin_of(value)
    except ValueError:
        logging.getLogger("tico.visuals").warning(
            "TICO_VISUAL_ORIGIN is not a valid URL; visuals show pictures, video and audio only until it is fixed"
        )
        return ""
    if visual and hostname(visual) == hostname(settings.public_url):
        raise ValueError(
            "TICO_VISUAL_ORIGIN must differ from the app's own hostname (TICO_PUBLIC_URL), whatever the scheme or port"
        )
    return visual


def mode(settings):
    """How visuals show, decided from the setup alone (Visuals always on; there is no switch): "full" with a separate
    visual address, where every inline kind is served from that address as in Visual replies; "media" without one, the
    fallback, where pictures, video and audio are served from the app's own address as media only and pages and SVG are
    cards that open the file viewer. A page or SVG is never served from the app's own address: not on a loopback
    install, and TICO_VISUAL_SAME_ORIGIN, the opt-in that once did it, is no longer read."""
    return "full" if getattr(settings, "visual_origin", "") else "media"


def shown(settings, c):
    """What Settings and the clients are told (config `visuals`): "full" with a visual address; "hosted" without one
    while Tico file hosting takes new files, so new pages and SVG show inline from the company's files address
    (tico_storage.visual_ready); "media" otherwise (pages and SVG are Open cards)."""
    if mode(settings) == "full":
        return "full"
    from .tico_storage import visual_address

    return "hosted" if visual_address(c)[1] else "media"


def src_for(app, settings, c, who, fid, version):
    """A fresh `src` for one version of a file, as `for_reader` gives a message's visual (same reader check, same
    address rules), or None: a type that doesn't show inline, a file `who` may not read, or a page or SVG this install
    can't show inline (an Open card). A page held in Tico file hosting gets a `src` on the app's own route, which
    checks the reader on every load and sends them on to a short link on the company's files address (`serve`)."""
    v = c.execute(
        "SELECT mime, size FROM bot_file_versions WHERE file_id=? AND version=?", (fid, int(version))
    ).fetchone()
    kind = kind_of(v["mime"], v["size"]) if v else "file"
    return view_for(app, settings, c, who, fid, version, kind).get("src") if kind in INLINE else None


def view_for(app, settings, c, who, fid, version, kind, later=None):
    """One version of a file of `kind` as a message's visual shows to `who` (for_reader): its `src` once `later`, if
    given, has run."""
    message = {"refs": {"attachments": [{"file_id": fid, "version": int(version), "kind": kind}]}}
    return for_reader(app, settings, c, who, [message], later)[0]["refs"]["attachments"][0]


# What the fallback serves from the app's own address: kinds that a browser only ever shows as media.
MEDIA = ("image", "video", "audio")


# ---------------------------------------------------------------------------------------------- attach
def parse(item):
    """(file id, version, title) from an attachment given as "<file id>@<version>" or {ref, title}."""
    ref, title = (item, "") if isinstance(item, str) else (item.ref, item.title or "")
    fid, number = ref.rsplit("@", 1)
    return fid, int(number), " ".join(str(title).split())[:TITLE_MAX]


def _head(blobs, digest):
    try:
        return b"".join(blobs.open_range(digest, 0, 15))
    except Exception:  # a copy still on its way to storage: judged by its type alone
        return b""


def _needs_head(mime, size):
    kind = KINDS.get(mime)
    return bool(kind and size is not None and size <= LIMITS[kind] and (mime in MAGIC or mime == "image/webp"))


@dataclass(frozen=True)
class PreparedSvg:
    digest: str | None
    size: int
    unembedded: tuple[str, ...] = ()


@dataclass(frozen=True)
class PreparedBlob:
    head: bytes = b""
    svg: PreparedSvg | None = None
    error: Exception | None = None


class PreparedVisuals:
    """Storage headers and sanitized SVG uploads staged outside SQLite's WriterGate for `attach`."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str, int], PreparedBlob] = {}
        self.staged: set[str] = set()

    def get(self, digest: str | None, mime: str, size: int | None) -> PreparedBlob | None:
        if not digest or size is None:
            return None
        return self._entries.get((digest, mime, int(size)))

    def release_uncommitted(self, store) -> None:
        if self.staged:
            _queue_orphan_purges(store, self.staged)


def _queue_orphan_purges(store, digests):
    """Queue newly staged SVG digests that are not referenced in `blobs` (handling outer rollbacks, inner
    savepoint rollbacks, held writes, and aborted prepares) via `file_library.queue_purge` instead of eager
    deletion."""
    try:
        from . import file_library
        from .store import H

        with store.read() as c:
            unreferenced = [
                digest
                for digest in sorted(digests)
                if not c.execute("SELECT 1 FROM blobs WHERE digest=? LIMIT 1", (digest,)).fetchone()
            ]
        if not unreferenced:
            return
        with store.transaction() as c:
            now = H.now()
            for digest in unreferenced:
                file_library.queue_purge(c, digest, "svg", now)
    except Exception:  # noqa: BLE001 - best-effort GC enqueue must not mask the transaction error
        logging.getLogger("tico.visuals").warning(
            "Failed to queue orphaned visual blobs %s for purge", sorted(digests), exc_info=True
        )


def _resolve_prepared_item(c, who, files, fid, number, *, task_id=None, conversation_id=None):
    """Read-only lookup of (digest, mime, size, is_versioned, page_kit) for an attachment `who` may open, or None."""
    from .bot_home_merge import file_in_room
    from .files import file_version
    from .store import Problem

    if task_id is not None:
        try:
            version = file_version(c, task_id, fid, number, auth=files.auth, who=who)
            is_versioned = bool(c.execute("SELECT 1 FROM bot_files WHERE id=?", (fid,)).fetchone())
        except Problem:
            if (
                number != 1
                or who.role not in ("owner", "human")
                or c.execute(
                    "SELECT 1 FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id WHERE v.blob_id=? "
                    "AND f.identity NOT LIKE 'chat-file:%'",
                    (fid,),
                ).fetchone()
            ):
                return None
            from .media import blob_for

            try:
                source = blob_for(c, files.auth, who, fid)
            except Problem:
                return None
            version = {"digest": source["digest"], "size": source["size"], "mime": source["content_type"]}
            is_versioned = True
    else:
        row = c.execute(
            "SELECT id, bot_id, scope, task_id, conversation_id, archived, state, identity FROM bot_files WHERE id=?",
            (fid,),
        ).fetchone()
        if not row or row["archived"] or not files.visible(c, who, row, {}):
            return None
        if conversation_id is not None:
            if not file_in_room(c, row["scope"], conversation_id):
                return None
        elif not (row["scope"] or "").startswith("conversation:"):
            return None
        version_row = c.execute(
            "SELECT digest, mime, size, page_kit FROM bot_file_versions WHERE file_id=? AND version=?", (fid, number)
        ).fetchone()
        if not version_row:
            return None
        version = dict(version_row)
        is_versioned = True
    digest = version.get("digest")
    size = version.get("size")
    if not digest or size is None:
        return None
    mime = (version.get("mime") or "").split(";", 1)[0].strip().lower()
    return digest, mime, int(size), is_versioned, version.get("page_kit")


def prepare(
    store,
    who,
    files,
    blobs,
    items,
    *,
    task_id=None,
    conversation_id=None,
    resolve_task=None,
    resolve_conversation=None,
    request=None,
    skip=False,
) -> PreparedVisuals:
    """Stage storage range reads, cleaned SVG uploads, and hosted-visual readiness checks outside SQLite's WriterGate.

    Visibility and room membership are re-checked inside `attach`'s write transaction (zero TOCTOU).
    Storage errors are captured on `PreparedBlob.error` and re-raised inside `attach` so auth, idempotency
    replay/conflict, missing/wrong-room 404s, and rule holds keep their exact original precedence.
    Any newly uploaded cleaned SVG digest that is not committed to `blobs` is queued for GC via
    `file_library.queue_purge` instead of eager deletion.
    """
    from .counsel import is_counsel
    from .store import Problem

    prepared = PreparedVisuals()
    if skip or not items or is_counsel(who):
        return prepared

    candidates: dict[tuple[str, str, int], tuple[bool, object]] = {}
    with store.read() as c:
        if request is not None and store.saved(c, who, request.url.path, request.headers.get("idempotency-key")):
            return prepared
        resolved_task = task_id
        if resolve_task is not None:
            try:
                resolved_task = resolve_task(c)
            except Problem:
                return prepared
        resolved_conv = conversation_id
        if resolve_conversation is not None:
            try:
                resolved_conv = resolve_conversation(c)
            except Problem:
                return prepared
        for item in items:
            try:
                fid, number, _ = parse(item)
            except ValueError:
                break
            found = _resolve_prepared_item(
                c, who, files, fid, number, task_id=resolved_task, conversation_id=resolved_conv
            )
            if found is None:
                # `attach` stops at the first invalid/unreadable/wrong-room attachment; do not stage later items.
                break
            digest, mime, size, is_versioned, page_kit = found
            key = (digest, mime, size)
            prev_ver, prev_kit = candidates.get(key, (False, page_kit))
            candidates[key] = (prev_ver or is_versioned, page_kit if page_kit is not None else prev_kit)

    warm_hosted = mode(store.settings) != "full" and getattr(blobs, "edge", None) is not None
    frames = ancestors(store.settings) if warm_hosted else ()
    for (digest, mime, size), (is_versioned, page_kit) in candidates.items():
        if not is_versioned:
            prepared._entries[(digest, mime, size)] = PreparedBlob()
            continue
        head = b""
        try:
            head = _head(blobs, digest) if _needs_head(mime, size) else b""
            kind = kind_of(mime, size, head)
            svg = None
            final_digest, final_size = digest, size
            if kind == "svg":
                data = blobs.get(digest)
                cleaned, unembedded = clean(data, kind, base=False)
                if cleaned != data:
                    candidate_digest = hashlib.sha256(cleaned).hexdigest()
                    with store.read() as c:
                        already_referenced = bool(
                            c.execute("SELECT 1 FROM blobs WHERE digest=? LIMIT 1", (candidate_digest,)).fetchone()
                        )
                    cleaned_digest = blobs.put(cleaned, mime)
                    if not already_referenced:
                        prepared.staged.add(cleaned_digest)
                    svg = PreparedSvg(digest=cleaned_digest, size=len(cleaned), unembedded=tuple(unembedded))
                    final_digest, final_size = cleaned_digest, len(cleaned)
                else:
                    svg = PreparedSvg(digest=None, size=len(data), unembedded=tuple(unembedded))
            if warm_hosted and kind in ("page", "svg"):
                from .tico_storage import visual_ready

                visual_ready(blobs, final_digest, final_size, mime, frames, kit=page_kit)
            prepared._entries[(digest, mime, size)] = PreparedBlob(head=head, svg=svg)
        except Exception as exc:  # noqa: BLE001 - re-raised inside attach() to preserve exact error/replay precedence
            prepared._entries[(digest, mime, size)] = PreparedBlob(head=head, error=exc)
    return prepared


@contextmanager
def preparing(
    store,
    who,
    files,
    blobs,
    items,
    *,
    task_id=None,
    conversation_id=None,
    resolve_task=None,
    resolve_conversation=None,
    request=None,
    skip=False,
):
    """Stage visual storage I/O before a write transaction and queue GC for any uncommitted SVG blobs on exit."""
    prepared = prepare(
        store,
        who,
        files,
        blobs,
        items,
        task_id=task_id,
        conversation_id=conversation_id,
        resolve_task=resolve_task,
        resolve_conversation=resolve_conversation,
        request=request,
        skip=skip,
    )
    try:
        yield prepared
    finally:
        prepared.release_uncommitted(store)


# A visual is a file of this conversation; any other file one may open is shared in its thread (thread_api.shared_files).
NOT_IN_ROOM = (
    "File version not found in this conversation. To share another file you can open, post it in the thread: "
    "tico thread post <thread> <text> --file <file id>@<version>"
)


def attach(c, who, files, blobs, items, *, task_id=None, conversation_id=None, prepared=None):
    """The stored attachments for a message, in the order given, and what each page left unembedded.

    Each is a version of a file on that task (files.comment_file's rule) or in that conversation. A page is posted
    as written; an SVG whose bytes would still load something from elsewhere gets a cleaned new version, and that
    version is the one posted. Over a size limit or of another type it is attached as a plain file (kind "file"), never a visual."""
    from .bot_home_merge import file_in_room
    from .counsel import no_attachments
    from .store import H, Problem
    from .files import comment_file

    no_attachments(who, items)
    out, report = [], []
    for item in items:
        fid, number, title = parse(item)
        if task_id:
            fid, version = comment_file(c, files.auth, files, who, task_id, fid, number)
        else:
            row = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
            if (
                not row
                or not file_in_room(c, row["scope"], conversation_id)
                or row["archived"]
                or not files.visible(c, who, row, {})
            ):
                raise Problem("not_found", NOT_IN_ROOM, 404)
            version = c.execute(
                "SELECT * FROM bot_file_versions WHERE file_id=? AND version=?", (fid, number)
            ).fetchone()
            if not version:
                raise Problem("not_found", NOT_IN_ROOM, 404)
            version = dict(version)
        digest = version.get("digest")
        mime = (version.get("mime") or "").split(";", 1)[0].strip().lower()
        size = version.get("size")
        is_versioned = bool(c.execute("SELECT 1 FROM bot_files WHERE id=?", (fid,)).fetchone())
        entry = prepared.get(digest, mime, size) if prepared is not None else None
        if not is_versioned:
            kind = "file"  # a legacy task attachment (task_assets) is not a versioned file: it stays a chip
        else:
            if entry is not None:
                head = entry.head
            elif digest and _needs_head(mime, size):
                head = _head(blobs, digest)
            else:
                head = b""
            kind = kind_of(mime, size, head)
        unembedded = []
        if kind == "svg":
            if entry is not None and entry.error is not None:
                raise entry.error
            if entry is not None and entry.svg is not None:
                unembedded = list(entry.svg.unembedded)
                if entry.svg.digest is not None:
                    version = _record_clean_version(c, who, files, fid, version, entry.svg.digest, entry.svg.size, mime)
                    kind = kind_of(mime, version["size"]) if entry.svg.size <= LIMITS[kind] else "file"
            else:
                data = blobs.get(digest)
                cleaned, unembedded = clean(data, kind, base=False)
                if cleaned != data:
                    version = _clean_version(c, who, files, blobs, fid, version, cleaned, mime)
                    kind = kind_of(mime, version["size"]) if len(cleaned) <= LIMITS[kind] else "file"
        number = int(version["version"])
        out.append(linked(fid, version, title, kind, unembedded))
        report.append({"ref": f"{fid}@{number}", "kind": kind, "unembedded": unembedded})
        H.event(
            c, who.actor, "message.visual", task_id or conversation_id, {"file": fid, "version": number, "kind": kind}
        )
    return out, report


def linked(fid, version, title="", kind=None, unembedded=()):
    """A message's attachment that names a version of a file rather than copying its bytes: every read checks its reader
    against the file now (a page's audience: files.page_ref_denials), and its address is the file's own."""
    number = int(version["version"])
    mime = (version.get("mime") or "").split(";", 1)[0].strip().lower()
    return {
        "id": fid,
        "file_id": fid,
        "version": number,
        "ref": f"{fid}@{number}",
        "title": title or version["name"],
        "kind": kind or kind_of(mime, version.get("size")),
        "name": version["name"],
        "size": version["size"],
        "content_type": version.get("mime") or mime,
        "url": f"/api/v2/files/{fid}?v={number}",
        **({"unembedded": list(unembedded)} if unembedded else {}),
    }


def _record_clean_version(c, who, files, fid, version, digest, size, mime):
    from . import file_library
    from .store import H
    from .blobs import register

    item = register(c, who, digest, size, version["name"], mime)
    current, title = c.execute("SELECT current_version,title FROM bot_files WHERE id=?", (fid,)).fetchone()
    number = current + 1
    files.insert_task_version(c, fid, number, item["id"], digest, size, version["name"], mime, who.actor, H.now())
    c.execute("UPDATE bot_files SET current_version=?,last_activity_at=? WHERE id=?", (number, H.now(), fid))
    file_library.index(c, fid, number, title, "", later=True)  # the background pass reads the cleaned words
    files.activity(
        c,
        fid,
        who.actor,
        "modified",
        version=number,
        digest=digest,
        detail={"reason": "visual: references that would load from elsewhere removed"},
    )
    return dict(c.execute("SELECT * FROM bot_file_versions WHERE file_id=? AND version=?", (fid, number)).fetchone())


def _clean_version(c, who, files, blobs, fid, version, cleaned, mime):
    digest = blobs.put(cleaned, mime)
    return _record_clean_version(c, who, files, fid, version, digest, len(cleaned), mime)


# ---------------------------------------------------------------------------------------------- read
INLINE = ("image", "svg", "page", "video", "audio")


def decorate(c, who, files, key, base, messages, full=True, hosted=None, later=None):
    """Each visual on these messages, as this reader sees it now: the file's current version, whether it was removed,
    its size in pixels, and fresh addresses on the visual route (the picture and, for a video, its poster). `base` is
    the address the route is on: the visual address, or "" for the app's own (the fallback, `full` False). In the
    fallback a page or SVG gets no `src`: it is a card with `open` true, its title and, when the file has one, a still
    preview (`preview_url`, a picture), and Open shows it in the file viewer. The exception is one `hosted(version)`
    says shows from Tico file hosting's address (tico_storage.visual_ready): it gets a `src` on the app's own route,
    which checks the reader and sends them there (`serve`). That check asks the files bucket, so with `later` (a list)
    it is not made here: a step that makes it is added to `later`, for the caller to run once it has let go of `c`."""
    cache, rows, served = {}, {}, {}
    # The visual route rebuilds a bot reader without its run (serve, token_reader), so a file this run sees but that
    # bare bot does not, a chat's file among them, gets no address: a file chip, not a link that always 404s.
    # A delegated token keeps both principals; serving checks the same pair as the ordinary file read.
    route = token_reader(c, files.auth, who.actor) if who.role == "bot" else who
    # The Rules Owner sees each file a message carries as its plain ref, never an address or what the file is: what it reads is
    # the one version its run was asked to read (backend/counsel.py run_read), through its own tool.
    from .counsel import is_counsel

    plain = is_counsel(who)
    from .files import (
        page_identities,
        prime_page_references,
        prime_visible,
        readable_page_refs,
        restricted_page_rows,
        version_refusal,
    )

    prime_page_references(c, [message for message in messages if message])
    # Every file and version these messages name, read together: a page of history is one query per table, not
    # three per attachment.
    wanted = {
        version_of(a)
        for message in messages
        if message and isinstance(message.get("refs"), dict)
        for a in (message["refs"].get("attachments") if isinstance(message["refs"].get("attachments"), list) else ())
        if isinstance(a, dict) and a.get("file_id")
    } - {None}
    versions = _prime(c, wanted, rows)
    if rows:
        restricted_page_rows(c, sorted(rows))  # kept for this snapshot: each attachment's check below reads it
        prime_visible(c, [row for row in rows.values() if row])
    # The pages each version's bytes belong to, for its blob check (version_refusal, page_blob_visible): one batch.
    if blobs := sorted({v["blob_id"] for v in versions.values() if v and v["blob_id"]}):
        page_identities(c, blobs)
    waiting = []
    for message in messages:
        if message:
            shown = readable_page_refs(c, files.auth, who, message, cache=cache)
            if shown != message:
                message.clear()
                message.update(shown)
        refs = (message or {}).get("refs")
        items = refs.get("attachments") if isinstance(refs, dict) else None
        if isinstance(refs, dict) and "attachments" in refs and not isinstance(items, list):
            message["refs"] = {k: v for k, v in refs.items() if k != "attachments"}  # a malformed list shows none
            continue
        if not isinstance(items, list) or not any(isinstance(a, dict) and a.get("file_id") for a in items):
            continue
        fresh = []
        for a in items:
            if not isinstance(a, dict) or not a.get("file_id"):
                fresh.append(a)
                continue
            if plain:
                fresh.append({k: a[k] for k in ("id", "file_id", "version", "ref", "kind") if k in a})
                continue
            named = version_of(a)
            if named is None:  # a malformed ref names nothing to read: shown as gone, never a failed read
                fresh.append(
                    {k: a[k] for k in ("id", "file_id", "version", "ref", "kind") if k in a} | {"removed": True}
                )
                continue
            fid, number = named
            if fid not in rows:  # one the reader check above put in place of what was named
                rows[fid] = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
            row = rows[fid]
            hidden = bool(row) and not row["archived"] and not files.visible(c, who, row, cache)
            if a.get("kind") not in INLINE and not hidden:
                fresh.append(a)  # a file kind with no address here: shown as stored, when it may be seen
                continue
            removed = not row or bool(row["archived"]) or hidden
            if not removed and (fid, number) not in versions:
                versions[(fid, number)] = c.execute(
                    "SELECT * FROM bot_file_versions WHERE file_id=? AND version=?", (fid, number)
                ).fetchone()
            v = None if removed else versions[(fid, number)]
            # A file this reader may not open says nothing of itself: not its name, title, type or size, whatever its
            # kind. A message can show a file from elsewhere (a review question's, backend/file_reviews.py) to a reader
            # of its task.
            shown = {k: a[k] for k in ("id", "file_id", "version", "ref", "kind") if k in a} if hidden else a
            view = {
                **shown,
                "removed": removed or v is None,
                "current_version": None if removed else row["current_version"],
            }
            # Nothing of its bytes (its size, a poster, an address) for a reader the download itself would refuse.
            if v is not None and not version_refusal(c, files.auth, who, row, number, v, cache):
                actor = who.actor
                here = base if route is who or (route and files.visible(c, route, row, served)) else None
                inline = full or a["kind"] in MEDIA
                # A page or SVG Tico file hosting may show: an Open card until `_settle` finds its copy there.
                sealed = a["kind"] == "page" and bool(v["app"])
                hostable = (
                    not inline
                    and not sealed
                    and fid not in restricted_page_rows(c, [fid])
                    and hosted is not None
                    and here is not None
                )
                delegated = getattr(who, "task_actor", "")
                src = (
                    here + "/visuals/" + mint(key, actor, fid, number, task_actor=delegated)
                    if (inline or hostable) and here is not None
                    else None
                )
                view["src"] = src if inline else None
                if sealed:
                    view["app"] = True  # framed sealed; the web app runs its bridge (backend/page_apps.py)
                if not inline:
                    view["open"] = True
                    if v["thumb_blob_id"] and here is not None:
                        view["preview_url"] = (
                            here + "/visuals/" + mint(key, actor, fid, number, "preview", task_actor=delegated)
                        )
                    if hostable:
                        waiting.append((view, {k: v[k] for k in ("digest", "size", "mime", "page_kit")}, src))
                for field in ("width", "height", "duration_ms"):
                    if v[field] is not None:
                        view[field] = v[field]
                if a["kind"] == "video" and v["poster_blob_id"] and here is not None:
                    view["poster_url"] = (
                        here + "/visuals/" + mint(key, actor, fid, number, "poster", task_actor=delegated)
                    )
            fresh.append(view)
        message["refs"] = {**message["refs"], "attachments": fresh}
    if waiting:
        if later is None:
            _settle(hosted, waiting)
        else:
            later.append(lambda: _settle(hosted, waiting))
    return messages


def _prime(c, wanted, rows):
    """The bot_files rows (into `rows`, None for a missing id) and the versions, by (file id, version), of `wanted`."""
    from .files import ANY_OF
    from .hubdb import chunks

    fids = sorted({fid for fid, _ in wanted})
    rows.update(dict.fromkeys(fids))
    for part in chunks(fids):
        for row in c.execute(f"SELECT * FROM bot_files WHERE id IN {ANY_OF}", (json.dumps(part),)):
            rows[row["id"]] = row
    versions = {}
    for part in chunks(sorted(wanted)):
        # json_each first (CROSS JOIN keeps that order): one primary-key lookup per named version.
        for v in c.execute(
            "SELECT v.* FROM json_each(?) j CROSS JOIN bot_file_versions v "
            "ON v.file_id=json_extract(j.value,'$[0]') AND v.version=json_extract(j.value,'$[1]')",
            (json.dumps(part),),
        ):
            versions[(v["file_id"], v["version"])] = v
    return {at: versions.get(at) for at in wanted}


def _settle(hosted, waiting):
    """Each page or SVG whose copy Tico file hosting holds (or can make) shows inline: its `src` on the app's route
    instead of an Open card. One question to the bucket per version, whichever messages show it."""
    ready = {}
    for view, v, src in waiting:
        known = (v["digest"], v["size"], v["mime"], v["page_kit"])
        if known not in ready:
            ready[known] = hosted(v)
        if ready[known]:
            view["src"] = src
            view.pop("open", None)
            view.pop("preview_url", None)


def version_of(a):
    """A stored attachment's (file id, version), or None when either is malformed (not a non-empty string id, or not a
    whole number SQLite can hold): such a ref is shown as gone."""
    fid, number = a.get("file_id"), a.get("version")
    if not isinstance(fid, str) or not fid:
        return None
    if number is None:
        number = 0
    elif isinstance(number, str) and number.isascii() and number.isdigit():
        number = int(number)
    elif not isinstance(number, int) or isinstance(number, bool):
        return None
    return (fid, number) if 0 <= number < 2**63 else None


def elsewhere(base, message, task=None):
    """The one line a message with visuals carries where it leaves Tico (Slack today; an email or push outlet later),
    as {"count", "label", "url"}, or None when it has none. Nothing visual is rendered there (Visual replies, choice 4).
    The link is a query, not a #fragment, because some clients drop fragments (ui/app/state.ts turns it into the
    route): a message on a task (`task`, as hubdb.message_task_id finds it) opens the task, a plain chat reply that
    bot's chat in the room the reply is in, each at the message. It names ids only; whether the reader may open them
    is checked when they do."""
    refs = (message or {}).get("refs") or {}
    count = sum(1 for a in refs.get("attachments") or [] if isinstance(a, dict) and a.get("kind") in INLINE)
    if not count:
        return None
    where = {"task": task} if task else {}
    sender = str(message.get("sender_id") or "")
    if not where and sender.startswith("bot:"):
        # A bot has more than one chat with a person (each Slack thread is a room of its own): name the room.
        where = {"bot": sender[4:], "conversation": message.get("conversation_id") or ""}
    url = (base or "") + "/" + ("?" + urlencode({**where, "message": message["id"]}) if where else "")
    return {"count": count, "label": f"{count} visual{'' if count == 1 else 's'} - view in Tico", "url": url}


def key_for(app, settings):
    """The signing key, read once per server."""
    if not getattr(app.state, "visual_key", None):
        app.state.visual_key = secret(settings)
    return app.state.visual_key


def for_reader(app, settings, c, who, messages, later=None):
    """decorate() for any path that hands messages to a reader: the conversation page and snapshot, a single message,
    task comments, the task page, the assistant room and the live event stream all go through here. With `later`, the
    files-bucket checks are left there to run after `c` is let go (decorate)."""
    from .tico_storage import visual_ready

    full, blobs, frames = mode(settings) == "full", app.state.blobs, ancestors(settings)

    def hosted(v):
        mime = (v["mime"] or "").split(";", 1)[0].strip().lower()
        return visual_ready(blobs, v["digest"], v["size"], mime, frames, kit=v["page_kit"])

    return decorate(
        c,
        who,
        app.state.files,
        key_for(app, settings),
        settings.visual_origin if full else "",
        messages,
        full,
        hosted,
        later,
    )


# ---------------------------------------------------------------------------------------------- serve
def on_host(request, origin):
    """Whether this request came in on `origin`'s host (the Host header, its default port dropped)."""
    try:
        want, got = urlsplit(origin or ""), urlsplit("//" + request.headers.get("host", ""))
        default = 443 if want.scheme == "https" else 80
        return bool(want.hostname) and (got.hostname, got.port or default) == (want.hostname, want.port or default)
    except ValueError:  # a malformed Host or origin is never the visual address
        return False


def token_reader(c, auth, actor):
    """The reader the visual route checks a token's actor as: a person as they are now, a bot as itself without any
    run (a token outlives the turn it was minted in), or None when neither exists."""
    from .auth import Identity
    from .store import H, Problem

    if not isinstance(actor, str) or actor == H.bot_actor(H.RULES_OWNER):
        return None  # the Rules Owner reads no visual: its grant is its run's, which a token does not carry
    try:
        if actor.startswith("human:"):
            return auth.identity_for_actor(c, actor)
        bot = H.bot(c, H.actor_id(actor)) if actor.startswith("bot:") else None
        return Identity(actor, "bot") if bot and bot.get("state") != "archived" else None
    except Problem:
        return None


def readable(c, auth, files, actor, task_actor, fid, number):
    """(reader, file row, stored version, page row or None) when the token's reader may read version `number` of the
    file now, else None. The checks the file's own download makes (files.version_refusal: a page's audience, its blob
    on every page that holds it, a postal scan's grant, the file's visibility), on the owner and access list as stored
    now (_snapshot adopts them first), and never an archived file or page. When the snapshot already reads a newer
    owner or list than the one in force (a change landed between the two), nothing is served: the next request adopts
    it."""
    from .files import stored_version, version_refusal

    if not auth.adopted(c):
        return None
    who = token_reader(c, auth, actor)
    if task_actor:
        from dataclasses import replace

        if not token_reader(c, auth, task_actor):
            return None
        who = replace(who, task_actor=task_actor) if who else None
    row = c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
    if not who or not row or row["archived"] or row["locator"] != "tico_blob" or not files.visible(c, who, row, {}):
        return None
    page = c.execute("SELECT audience,archived FROM pages WHERE file_id=?", (fid,)).fetchone()
    if page and page["archived"]:
        return None
    v = stored_version(c, fid, number)
    if not v or version_refusal(c, auth, who, row, number, v):
        return None
    return who, row, v, page


@contextmanager
def _snapshot(store, auth):
    """A read in one snapshot (as events.read): the reader's access checks and the rows served or filled under them
    agree, with no write committing between them. The owner and access list as stored now are adopted first, outside
    the snapshot (auth.sync_access: this route has no sign-in to adopt them), so an old snapshot never puts back the
    shared policy a newer request already read."""
    with store.read() as c:
        auth.sync_access(c)
        c.execute("BEGIN")
        try:
            yield c
        finally:
            if c.in_transaction:
                c.rollback()


def serve(request, store, auth, files, blobs, key, ancestors, token, full=True, visual_origin=""):
    """GET /visuals/<token>: one visual for the reader the token names, checked again on every request. The route
    answers on every host the server does, the app's own included, so a page or SVG is served only to a request that
    came in on the visual address (`visual_origin`, in full mode); anywhere else, the app's own address and the whole
    fallback (`full` False), the route serves media only. A poster or preview that is not a picture is refused.
    A page or SVG held in Tico file hosting's bucket is never served from here, in either mode: once the reader is
    checked, they are sent (302) to a four-minute link to its hosted copy on the company's address
    (tico_storage.visual_link)."""
    from fastapi.responses import Response
    from .file_delivery import serve as deliver

    gone = Response(status_code=404, headers=_headers("default-src 'none'; sandbox", "attachment"))
    found = read(key, token, principals=True)
    if not found:
        return gone
    actor, fid, number, part, task_actor = found
    with _snapshot(store, auth) as c:
        checked = readable(c, auth, files, actor, task_actor, fid, number)
        if not checked:
            return gone
        who, row, v, page = checked
        kit = v["page_kit"]
        from . import page_access

        restricted = bool(page and page_access.is_restricted_audience(page["audience"]))
        mime = (v["mime"] or "").split(";", 1)[0].strip().lower()
        kind = kind_of(mime, v["size"])
        # An app version is sealed and never the shared hosted copy; only the current one gets its bridge and key.
        app = bool(page and v["app"]) and kind == "page" and not part
        bridge = app and number == row["current_version"]
        if part in ("poster", "preview"):
            # A video's poster, or the still preview of a page or SVG shown as a card: always a picture.
            blob_id = v["poster_blob_id"] if part == "poster" else v["thumb_blob_id"]
            still = c.execute("SELECT * FROM blobs WHERE id=?", (blob_id,)).fetchone() if blob_id else None
            if not still or (kind != "video" if part == "poster" else kind not in ("page", "svg")):
                return gone
            blob = dict(still)
            mime = (blob.get("content_type") or "").split(";", 1)[0].strip().lower()
            kind = KINDS.get(mime)
            if kind != "image":
                return gone
            blob["content_type"] = mime
        elif kind not in INLINE:
            return gone
        else:
            blob = {"digest": v["digest"], "size": v["size"], "name": v["name"], "content_type": mime}
    if kind in ("page", "svg") and not part:
        from .tico_storage import visual_link

        # A page with live blocks never has a hosted copy (tico_storage.make_visual), so it is filled in below.
        link = None if restricted or app else visual_link(blobs, blob["digest"], blob["size"], mime, ancestors, kit=kit)
        if link:
            return Response(
                status_code=302,
                headers={"Location": link, "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"},
            )
        if not (full and on_host(request, visual_origin)):
            return gone
    if kind in ("page", "svg"):
        data = blobs.get(blob["digest"])
        # An app's live tags stay unfilled: it reads only through its bridge, cut to its writer's reach (page_apps).
        text = data.decode("utf-8", errors="replace") if kind == "page" and not part and not app else ""
        is_live = bool(text) and has_live(text)
        # Seal live pages too (opaque origin, no allow-same-origin), so sibling frames on visual_origin cannot read filled DOM.
        rule = policy(kind, ancestors, sealed=app or is_live)
        if is_live:
            # Filled in for this reader alone, with what they may see now: checked again in this read, so access
            # taken away since the read above is honoured before any live tag is filled.
            with _snapshot(store, auth) as c:
                checked = readable(c, auth, files, actor, task_actor, fid, number)
                if not checked:
                    return gone
                writer = token_reader(c, auth, checked[2]["actor"])
                data = fill_live(text, c, checked[0], auth, files, key, visual_origin, writer).encode("utf-8")
        if bridge:
            from .page_apps import nonce, with_bridge

            data = with_bridge(data, nonce(key, actor, fid, number))
        data = with_reporter(data, kit) if kind == "page" else clean(data, kind)[0]
        response = Response(
            data if request.method != "HEAD" else b"",
            media_type=mime,
            headers={**_headers(rule), "Content-Length": str(len(data))},
        )
        return response
    rule = policy(kind, ancestors, sealed=app)
    response = deliver(request, blobs, blob, True)
    response.headers.update(_headers(rule, disposition(mime)))
    return response


def disposition(mime):
    """Inline only for a picture, video or audio type a browser shows as media; anything else is a download."""
    return "inline" if KINDS.get(mime) in MEDIA else "attachment"


def _headers(rule, how="inline"):
    return {
        "Content-Security-Policy": rule,
        "Cross-Origin-Resource-Policy": "cross-origin",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-cache, no-transform",
        "Content-Disposition": how,
    }


def wire(app, settings):
    """create_app's `visual_view`, made where the old register call stood. The route below reads the app's settings,
    files and blobs on each request."""

    def visual_view(c, who, rows):
        """Messages with each visual as this reader sees it now: fresh addresses on /visuals (backend/visuals.py), on the
        visual address or, in the fallback, the app's own (pictures, video and audio only)."""
        return for_reader(app, settings, c, who, rows)

    return visual_view


router = api_routing.router()


@router.api_route("/visuals/{token}", methods=["GET", "HEAD"], include_in_schema=False)
def visual(request: Request, token: str, deps: Injected):
    """A visual for inline display, apart from the app's sign-in: the signed token is the only credential, and
    the reader it names is checked again on every request (each range request too)."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    app = request.app

    def visual_key():
        return key_for(app, settings)

    def visual_ancestors():
        return ancestors(settings)

    files: Files = app.state.files
    blobs: Blobs = app.state.blobs
    return serve(
        request,
        store,
        auth,
        files,
        blobs,
        visual_key(),
        visual_ancestors(),
        token,
        full=mode(settings) == "full",
        visual_origin=settings.visual_origin,
    )
