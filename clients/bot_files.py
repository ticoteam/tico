"""What a bot may publish as a file, checked the same way by the hub, the runner and `tico file`.

The rule people have: any work file goes, whatever its type. An agent is refused only secrets (credential-like
names) and programs a computer runs (check_program).

Pure stdlib. The server repeats every rule here (backend/files.py): this module is what lets the
client refuse early, with a reason, before any bytes are sent. See docs/files.md.
"""

import hashlib
import io
import mimetypes
import os
import posixpath
import re
import subprocess
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

MB = 1024 * 1024
ATTACHMENT_MAX_BYTES = 50_000_000
MAX_BYTES = 25 * MB  # every kind but video and audio
MEDIA_MAX_BYTES = 2048 * MB  # video and audio: the server's upload limit (TICO_UPLOAD_MAX_BYTES) by default
MEDIA_KINDS = ("video", "audio")
# A task's documents (backend/task_documents.py): one of each per task, each a versioned HTML file.
# The first ones are the names a stage approves (backend/task_requirements.py APPROVED), in its order.
DOCUMENTS = (
    "Spec",
    "QA report",
    "Release report",
    "Invoice",
    "Proposal",
    "Results",
    "Checked in production",
    "Email",
)
DEFAULT_FOLDERS = ("reports/", "artifacts/")

# The content type each common extension is stored with; any other file goes as the platform guesses it.
TYPES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".html": "text/html",
    ".htm": "text/html",
    ".pdf": "application/pdf",
    ".rtf": "application/rtf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".m4v": "video/x-m4v",
    ".aac": "audio/aac",
    ".srt": "application/x-subrip",
    ".vtt": "text/vtt",
}
# Programs, installers and scripts a computer runs: never published, whatever else the file is.
EXECUTABLE = frozenset(
    ".app .apk .appimage .bat .cmd .com .command .cpl .deb .dll .dmg .dylib .elf .exe .hta .ipa .jar "
    ".lnk .msi .msp .mpkg .pif .pkg .ps1 .psm1 .reg .rpm .run .scr .sh .bash .zsh .csh .ksh .so .sys .vbe .vbs "
    ".wsf .wsh".split()
)
# The first bytes of a program: ELF and Mach-O (either byte order, 32 or 64 bit, and universal). A Windows program
# carries its extension (.exe, .dll), and "MZ" alone also starts ordinary text.
PROGRAM_MAGIC = (
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
)
KINDS = {
    ".mp4": "video",
    ".webm": "video",
    ".mov": "video",
    ".mp3": "audio",
    ".wav": "audio",
    ".m4a": "audio",
    ".ogg": "audio",
    ".md": "document",
    ".markdown": "document",
    ".txt": "document",
    ".pdf": "document",
    ".rtf": "document",
    ".doc": "document",
    ".docx": "document",
    ".odt": "document",
    ".html": "document",
    ".htm": "document",
    ".csv": "spreadsheet",
    ".tsv": "spreadsheet",
    ".xls": "spreadsheet",
    ".xlsx": "spreadsheet",
    ".ods": "spreadsheet",
    ".json": "data",
    ".yaml": "data",
    ".yml": "data",
    ".ppt": "slides",
    ".pptx": "slides",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".webp": "image",
    ".svg": "image",
    ".m4v": "video",
    ".aac": "audio",
}
# Documents and media can describe credentials without being credential files.
DOCUMENT_MEDIA_SUFFIXES = frozenset(".html .md .pdf .txt .png .jpg .jpeg .webp .svg .docx .pptx .mp4".split())
CREDENTIAL_FILE = re.compile(
    r"^\.env|^\.(credentials?|secrets?|passwords?|passwd|netrc|npmrc|pypirc)(\.|$)|^\.?(id_rsa|id_ed25519|kubeconfig)(\.|$)"
    r"|\.(pem|key|p12|pfx|keystore|jks)$",
    re.I,
)
CREDENTIAL_NAME = re.compile(
    r"(^|[._\-\s])(env|credentials?|secrets?|passwords?|passwd|api[-_ ]?keys?|private[-_ ]?keys?|"
    r"id_rsa|id_ed25519|netrc|npmrc|pypirc|kubeconfig)($|[._\-\s])",
    re.I,
)


def credential_file(name):
    suffix = Path(name).suffix.lower()
    return CREDENTIAL_FILE.search(name) or (suffix not in DOCUMENT_MEDIA_SUFFIXES and CREDENTIAL_NAME.search(name))


class Refused(ValueError):
    """A file or link Tico will not take; the message says why in plain words."""


def kind_of(name):
    return KINDS.get(Path(str(name)).suffix.lower(), "file")


def check_name(name):
    """The display name and content type of an allowed file, or Refused."""
    base = posixpath.basename(str(name or "").replace("\\", "/")).strip()
    base = re.sub(r"[\x00-\x1f\x7f]", "", base)[:200]
    if base in ("", ".", ".."):
        raise Refused(f"{base or 'that name'} is not a file name Tico publishes")
    if credential_file(base):
        raise Refused(f"{base} looks like a credential, so it is never published")
    check_program(base)
    return base, TYPES.get(Path(base).suffix.lower()) or mimetypes.guess_type(base)[0] or "application/octet-stream"


def check_program(name, head=b""):
    """Refuses a program an agent would publish: an EXECUTABLE extension, a program's first bytes (`head`, when
    known), or a script (`#!`) with no extension. A `.py` that starts with `#!` is source, so it goes. Trailing dots
    are no extension (`run.` is `run`, `tool.exe.` is `tool.exe`), as the runner reads them."""
    base = posixpath.basename(str(name or "").replace("\\", "/")).strip()
    suffix = Path(base.rstrip(".") or "x").suffix.lower()
    head = bytes(head[:16])
    if suffix in EXECUTABLE or head.startswith(PROGRAM_MAGIC) or (not suffix and head.startswith(b"#!")):
        raise Refused(f"{base} is a program, so it is never published")


def is_media(name):
    return kind_of(name) in MEDIA_KINDS


# The first bytes each video and audio extension must have: a renamed file is refused, not published under a new name.
MEDIA_SIGNATURES = {
    ".mp4": "ftyp",
    ".m4v": "ftyp",
    ".mov": "ftyp",
    ".m4a": "ftyp",
    ".webm": "ebml",
    ".mp3": "mp3",
    ".wav": "riff",
    ".ogg": "ogg",
    ".aac": "adts",
}


def media_matches(name, head):
    """True when the first bytes (at least 16 when the file has them) are the container the name says."""
    head = bytes(head[:16])
    kind = MEDIA_SIGNATURES.get(Path(str(name)).suffix.lower())
    if kind is None:
        return True
    if kind == "ftyp":  # MP4, M4V, M4A and MOV start with a box whose type is ftyp (or an old QuickTime box)
        return len(head) >= 8 and head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot")
    if kind == "ebml":
        return head[:4] == b"\x1a\x45\xdf\xa3"
    if kind == "mp3":
        return head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0)
    if kind == "riff":
        return head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    if kind == "ogg":
        return head[:4] == b"OggS"
    return len(head) >= 2 and head[0] == 0xFF and head[1] & 0xF6 == 0xF0  # ADTS (AAC)


def check_size(size, name="", *, max_bytes=None):
    """Refuses an empty file, or one over the cap for its kind (video and audio have their own)."""
    if max_bytes is None:
        cap = MEDIA_MAX_BYTES if is_media(name) else MAX_BYTES
        unit = MB
    else:
        cap, unit = max_bytes, 1_000_000
    if size <= 0:
        raise Refused("An empty file is not published")
    if size > cap:
        raise Refused(f"A file is at most {cap // unit} MB; this one is {size // unit} MB")


def local_file(root, rel, extra_types=(), *, max_bytes=None):
    """(real path, relative posix name) of a file inside `root` a bot may publish, or Refused.

    Refuses a path that leaves the root, any symlink on the way, anything that is not a regular
    file, a hard-linked file, a credential-like name, a program and a file over the size cap.
    """
    root = Path(root).resolve()
    text = str(rel)
    if "\x00" in text:
        raise Refused("That path is not valid")
    candidate = Path(text) if os.path.isabs(text) else root / text
    # Walk the parts by hand: resolve() would follow a link before it could be refused.
    try:
        relative = candidate.relative_to(root) if candidate.is_absolute() else candidate
    except ValueError:
        raise Refused("That path is outside the bot's checkout") from None
    parts = [p for p in relative.parts if p not in ("", ".")]
    if not parts or ".." in parts:
        raise Refused("That path is outside the bot's checkout")
    walk = root
    for part in parts:
        walk = walk / part
        if walk.is_symlink():
            raise Refused(f"{part} is a symbolic link, which is never published")
    if not walk.is_file():
        raise Refused(f"{'/'.join(parts)} is not a regular file")
    if root not in walk.resolve().parents:
        raise Refused("That path is outside the bot's checkout")
    if Path(walk.name).suffix.lower() in extra_types:  # e.g. a font a visual page embeds (clients/visual_embed.py)
        if credential_file(walk.name):
            raise Refused(f"{walk.name} looks like a credential, which is never published")
    else:
        check_name(walk.name)
    info = walk.stat()
    if info.st_nlink > 1:
        raise Refused(f"{'/'.join(parts)} has more than one hard link, so it may be another file under a new name")
    check_size(info.st_size, walk.name, max_bytes=max_bytes)
    return walk, "/".join(parts)


def read_local(root, rel):
    """(name, content type, bytes, relative name) for a file `local_file` accepts, read whole: the 25 MB cap
    for every kind. Video and audio that are larger stream from the path (`tico file publish`)."""
    path, relative = local_file(root, rel)
    with open(path, "rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise Refused(f"A file read whole is at most {MAX_BYTES // MB} MB; {path.name} is larger")
    check_size(len(data), path.name)
    name, content_type = check_name(path.name)
    check_program(name, data)
    if not media_matches(name, data):
        raise Refused(f"{name} is not that kind of file: its first bytes do not match")
    return name, content_type, data, relative


def check_media(path, name):
    """Refuses a video or audio file whose first bytes are not the container its name says (a renamed file)."""
    with open(path, "rb") as stream:
        if not media_matches(name, stream.read(16)):
            raise Refused(f"{name} is not that kind of file: its first bytes do not match")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def checkout_root(cwd=None):
    """The git checkout the command runs in (a bot's repository), else the directory itself."""
    cwd = Path(cwd or os.getcwd())
    try:
        top = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if top.returncode == 0 and top.stdout.strip():
            return Path(top.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return cwd


def pushed_commit(root, rel):
    """The commit a file is committed at, once that commit is on the remote; "" otherwise."""

    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=15, check=False)

    try:
        if git("ls-files", "--error-unmatch", "--", rel).returncode != 0:
            return ""
        if git("diff", "--quiet", "HEAD", "--", rel).returncode != 0:
            return ""
        ahead = git("rev-list", "--count", "@{u}..HEAD")
        head = git("rev-parse", "HEAD")
        if ahead.returncode != 0 or ahead.stdout.strip() != "0" or head.returncode != 0:
            return ""
        return head.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# ----------------------------------------------------------------------------- links
GOOGLE_PATHS = {
    "document": "document",
    "spreadsheets": "spreadsheet",
    "presentation": "slides",
    "forms": "form",
    "file": "file",
    "drawings": "image",
}
PROVIDERS = (
    ("google", "Google", ("docs.google.com", "drive.google.com", "sheets.google.com", "slides.google.com")),
    ("notion", "Notion", ("notion.so", "notion.site")),
    ("figma", "Figma", ("figma.com",)),
    ("github", "GitHub", ("github.com",)),
)
TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|mc_)", re.I)


def provider_of(host):
    host = host.lower()
    for key, label, hosts in PROVIDERS:
        if any(host == h or host.endswith("." + h) for h in hosts):
            return key, label
    return "web", host


def normalize_link(raw):
    """(url to open, canonical identity, kind, provider key, provider label) for an HTTPS document, or Refused.

    Google Docs, Sheets, Slides and Drive links with the same file id are one file whatever the
    path (`/edit`, `/view`, `?usp=sharing`). Anything else is `url:` plus the address without a
    fragment or tracking parameters.
    """
    text = str(raw or "").strip()
    if not text or len(text) > 2000 or re.search(r"[\x00-\x20\x7f]", text):
        raise Refused("Give one https:// link")
    parts = urlsplit(text)
    if parts.scheme.lower() != "https":
        raise Refused("Only https:// links can be added")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or parts.username or parts.password:
        raise Refused("A link cannot carry a user name or password")
    if "." not in host or re.fullmatch(r"[\d.]+|\[.*\]|.*:.*", host) or host == "localhost" or host.endswith(".local"):
        raise Refused("Link to a document on a public https:// site, not an address on a private network")
    try:
        port = parts.port
    except ValueError:
        raise Refused("That link's port is not valid") from None
    provider, label = provider_of(host)
    segments = [s for s in parts.path.split("/") if s]
    google = None
    if provider == "google":
        if host == "docs.google.com" and len(segments) >= 3 and segments[0] in GOOGLE_PATHS and segments[1] == "d":
            google = (segments[2], GOOGLE_PATHS[segments[0]])
        elif host == "drive.google.com" and len(segments) >= 3 and segments[:2] == ["file", "d"]:
            google = (segments[2], "file")
        elif host == "drive.google.com":
            ident = dict(parse_qsl(parts.query)).get("id")
            if ident:
                google = (ident, "file")
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not TRACKING.match(k)])
    netloc = host + (f":{port}" if port not in (None, 443) else "")
    url = urlunsplit(("https", netloc, quote(parts.path, safe="/%:@!$&'()*+,;=~-._") or "/", query, ""))
    if google and re.fullmatch(r"[A-Za-z0-9_-]{10,200}", google[0]):
        return url, "google-drive:" + google[0], google[1] if google[1] != "file" else "document", provider, label
    canonical = urlunsplit(("https", netloc, quote(parts.path.rstrip("/"), safe="/%:@!$&'()*+,;=~-._"), query, ""))
    kind = "design" if provider == "figma" else "document"
    return url, "url:" + canonical, kind, provider, label


# ----------------------------------------------------------------------------- S3
S3_URI = re.compile(r"^s3://([a-z0-9][a-z0-9.\-]{1,61}[a-z0-9])/(.+)$")


def parse_s3(uri):
    match = S3_URI.match(str(uri or "").strip())
    if not match or re.search(r"[\x00-\x1f\x7f]", match.group(2)) or len(match.group(2)) > 1024:
        raise Refused("Use s3://bucket/key")
    return match.group(1), match.group(2)


def fetch_s3(uri, client=None, run=subprocess.run):
    """(name, content type, bytes, etag) of an S3 object, read with the credentials this computer has.

    boto3 when it is installed, else the aws CLI. The size and type are checked before the bytes
    are read. `client` is a boto3-shaped client (tests pass a stub).
    """
    bucket, key = parse_s3(uri)
    name, content_type = check_name(posixpath.basename(key))
    if is_media(name):
        raise Refused("Video and audio are copied to a file, not held in memory: use fetch_s3_file")
    data = bytearray()

    def take(body):
        # Reads at most the cap plus one byte, so a larger object is refused without being held.
        data.extend(body.read(MAX_BYTES + 1))

    etag = _s3_etag(_s3_fetch(bucket, key, client, run, take))
    check_size(len(data))
    if not etag:
        etag = "sha256:" + sha256(bytes(data))
    return name, content_type, bytes(data), etag


def fetch_s3_file(uri, workdir, client=None, run=subprocess.run):
    """(name, content type, path, etag) of a video or audio S3 object, copied in chunks to a file inside `workdir`.

    The file is never held whole in memory. The caller removes `workdir` once it has sent the bytes.
    """
    bucket, key = parse_s3(uri)
    name, content_type = check_name(posixpath.basename(key))
    path = Path(workdir) / ("object" + Path(name).suffix.lower())
    with path.open("wb") as out:

        def take(body):
            copied = 0
            while chunk := body.read(MB):
                copied += len(chunk)
                check_size(copied, name)
                out.write(chunk)

        head = _s3_fetch(bucket, key, client, run, take, path=path)
    size = path.stat().st_size
    check_size(size, name)
    etag = _s3_etag(head)
    if not etag:
        etag = "sha256:" + file_sha256(path)
    return name, content_type, path, etag


def _s3_fetch(bucket, key, client, run, take, path=None):
    """Checks the object's size, then hands its body to `take`. boto3 when it is installed, else the aws CLI.

    The size is checked before any byte is read. With `path`, the aws CLI writes the object there.
    """
    if client is None:
        try:
            import boto3

            client = boto3.client("s3")
        except ImportError:
            client = None
    if client is not None:
        head = client.head_object(Bucket=bucket, Key=key)
        check_size(int(head.get("ContentLength") or 0), posixpath.basename(key))
        version = head.get("VersionId")
        extra = {"VersionId": version} if version else {}
        take(client.get_object(Bucket=bucket, Key=key, **extra)["Body"])
    else:
        import json

        def aws(*args):
            done = run(["aws", *args], capture_output=True, timeout=3600 if path else 300)
            if done.returncode != 0:
                raise Refused(
                    "The aws CLI could not read that object: " + done.stderr.decode("utf-8", "replace")[-200:]
                )
            return done.stdout

        head = json.loads(aws("s3api", "head-object", "--bucket", bucket, "--key", key, "--output", "json") or b"{}")
        check_size(int(head.get("ContentLength") or 0), posixpath.basename(key))
        if path is None:
            take(io.BytesIO(aws("s3", "cp", f"s3://{bucket}/{key}", "-")))
        else:
            aws("s3", "cp", f"s3://{bucket}/{key}", str(path))
    return head


def _s3_etag(head):
    etag = str(head.get("ETag") or "").strip('"')
    if head.get("VersionId") and head["VersionId"] != "null":
        etag += "@" + head["VersionId"]
    return etag


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(MB):
            digest.update(chunk)
    return digest.hexdigest()
