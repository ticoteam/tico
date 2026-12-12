# pyright: strict
"""The answers of the Files routes (backend/files.py, file_signings.py, file_library.py, file_details.py)."""

from __future__ import annotations

from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import Field

from ._base import answer
from .conversations import ReviewAnswer, TaskReviewAskView
from .pages import PageLinkView, PageWriter


@answer
class VersionReview(TypedDict):
    note: str | None
    comment_id: str | None
    ask: TaskReviewAskView | None
    answers: list[ReviewAnswer]


@answer
class BotFileParent(TypedDict):
    id: str
    title: str


@answer
class BotFile(TypedDict):
    id: str
    bot: str
    title: str
    kind: str
    """the stored kind (document, spreadsheet, slides, design, image, video, audio, data…); the list's `kind` filter takes `library_kind`, not this"""
    library_kind: Literal["page", "document", "image", "data", "media", "other"]
    """the Library kind, the word `kind=` filters by: page for a page, else from the stored kind"""
    mime: NotRequired[str]
    locator: str
    scope: str
    version: int
    state: str
    synced: bool
    size: NotRequired[int | None]
    name: NotRequired[str | None]
    thumb_blob_id: NotRequired[str | None]
    """set when an image has a small preview at /api/v2/files/{id}/thumb"""
    poster_blob_id: NotRequired[str | None]
    """set when a video has a frame to show at /api/v2/files/{id}/poster"""
    open: dict[str, Any] | None
    """{type: tico|external, url}: a Tico route, or the provider's address; null when nothing can be opened"""
    provider: NotRequired[str]
    provider_label: NotRequired[str]
    note: NotRequired[str]
    source: NotRequired[str]
    task_id: NotRequired[str | None]
    task_title: NotRequired[str | None]
    working: bool
    github_url: NotRequired[str | None]
    actor: NotRequired[str | None]
    action: NotRequired[str | None]
    first_activity_at: NotRequired[str]
    last_activity_at: str
    archived: NotRequired[bool]
    tags: NotRequired[list[FileTag]]
    """the file's details only (getBotFile)"""
    links: NotRequired[list[PageLinkView]]
    """the file's details only: structured relations"""
    metadata: NotRequired[dict[str, Any]]
    """the file's details only: a team's own fields"""
    parent: NotRequired[BotFileParent | None]
    """the file's details only: the file it was made from, when the caller may read it"""
    may_edit: NotRequired[bool]
    """the file's details only: may change tags and metadata"""
    visual_src: NotRequired[str | None]
    """the file's details only, a page: the address it shows live from; null when this install cannot show it inline"""
    visual_app: NotRequired[bool]
    """the file's details only, a page: it shows as an app"""


@answer
class BotFileList(TypedDict):
    bot: str
    files: list[BotFile]
    total: int | None
    """the files the caller sees; null for media=1, which counts nothing"""
    next_cursor: str | None
    has_more: bool
    can_manage: bool
    actors: NotRequired[dict[str, str]]
    """On reads: display names for every actor id in the answer, {"human:ana": "Ana Alvarez"}"""


@answer
class BotFileMentions(TypedDict):
    bot: str
    files: dict[str, BotFile]
    """{name as sent, trimmed: the file}; a name that is not exactly one file the caller may see (none, two or more, or one they may not read) is absent"""


@answer
class BotFileResult(TypedDict):
    file: dict[str, Any]
    created: NotRequired[bool]


# GET /api/v2/files/{fid}/info: the file as its bot's list shows it, with its details (files.Files.info).
@answer
class BotFileShown(TypedDict):
    file: BotFile


@answer
class FileTag(TypedDict):
    id: str
    key: str
    label: str


@answer
class FileTags(TypedDict):
    file: str
    tags: list[FileTag]


@answer
class FileMetadata(TypedDict):
    file: str
    metadata: dict[str, Any]


@answer
class FileActivity(TypedDict):
    file: str
    activity: list[Any]
    actors: dict[str, str]
    """On reads: display names for every actor id in the answer, {"human:ana": "Ana Alvarez"}"""


@answer
class FileVersionSigned(TypedDict):
    by: str
    by_name: str
    at: str


@answer
class FileVersion(TypedDict):
    version: int
    current: bool
    signed: FileVersionSigned | None
    """who signed it in Tico, when a signing made this version"""
    name: str
    size: int
    mime: str
    digest: str
    actor: str
    created_at: str
    url: str
    """where its bytes download from"""
    github_url: str | None
    width: int | None
    height: int | None
    duration_ms: int | None
    poster_blob_id: str | None
    thumb_blob_id: str | None
    media_state: Literal["ready", "pending", "none"]


# One version as files.Files.versions lists it, newest first; `signed` on a version a signing made.
@answer
class FileVersions(TypedDict):
    file: str
    versions: list[FileVersion]


@answer
class FileSigningMarks(TypedDict):
    kind: Literal["signature", "text", "date"]
    page: int


@answer
class FileSigning(TypedDict):
    id: str
    file_id: str
    task_id: NotRequired[str | None]
    signer: str
    """the person who signed, as an actor id (human:...)"""
    signer_name: str
    before_version: int
    """the version the person signed"""
    after_version: int
    """the version their signing made"""
    before_sha256: str
    after_sha256: str
    marks: list[FileSigningMarks]
    created_at: str
    ip_address: NotRequired[str | None]
    """people only: the address the signing came from"""
    user_agent: NotRequired[str | None]
    """people only: the browser it came from"""


@answer
class FileSignings(TypedDict):
    file: str
    signings: list[FileSigning]


@answer
class FileSigningResult(TypedDict):
    file_id: str
    version: int
    signing: FileSigning


@answer
class MySignatureItem(TypedDict):
    image: str
    updated_at: str


@answer
class MySignature(TypedDict):
    signature: MySignatureItem | None


@answer
class LibraryFile(TypedDict):
    id: str
    bot: str
    bot_name: NotRequired[str]
    title: str
    kind: str
    library_kind: Literal["page", "document", "image", "data", "media", "other"]
    kind_label: NotRequired[str]
    version: int
    last_activity_at: str
    archived: NotRequired[bool]
    page: NotRequired[dict[str, Any] | None]
    """{cadence, archived} for a page"""
    pins: NotRequired[list[Any]]
    """Where the file is pinned, when pins exist"""
    tags: NotRequired[list[FileTag]]
    links: NotRequired[Annotated[list[PageLinkView], Field(max_length=5)]]
    links_more: NotRequired[int]
    writers: NotRequired[list[PageWriter]]
    may_write: NotRequired[bool]


@answer
class FileLibrary(TypedDict):
    files: list[LibraryFile]
    has_more: bool
    next_cursor: str | None


@answer
class FileSearchHitPageMarks(TypedDict):
    has_app: bool
    live: bool
    approved: bool
    stale_days: int | None


@answer
class FileSearchHit(TypedDict):
    id: str
    title: str
    kind: str
    library_kind: str
    bot: str
    bot_name: str
    version: int
    updated_at: str
    url: str | None
    page: bool
    excerpt: str
    score: float
    links: Annotated[list[PageLinkView], Field(max_length=5)]
    links_more: int
    writers: list[PageWriter]
    may_write: bool
    tags: NotRequired[list[FileTag]]
    page_marks: NotRequired[FileSearchHitPageMarks]


@answer
class FileSearch(TypedDict):
    results: list[FileSearchHit]


@answer
class FileDeleted(TypedDict):
    deleted: str
    versions: int
