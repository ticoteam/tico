# pyright: strict
"""The answers of the Docs routes (backend/docs.py, doc_sources.py, librarian.py, context_search.py)."""

from __future__ import annotations

from typing import Annotated, Any, Literal, NotRequired, TypedDict


from ._base import ONE_OF, answer


@answer
class InternalDocRow(TypedDict):
    id: str
    path: str
    title: str
    updated_at: str
    updated_by_id: str
    locked: bool
    starred: NotRequired[bool]
    version: int
    updated_by_name: str
    """Display name of updated_by"""


@answer
class InternalDoc(TypedDict):
    id: str
    path: str
    title: str
    body: str
    locked: bool
    starred: NotRequired[bool]
    version: int
    created_by_id: str
    created_at: str
    updated_by_id: str
    updated_at: str
    archived: bool
    created_by_name: str
    updated_by_name: str
    """Display name of updated_by"""


@answer
class InternalDocList(TypedDict):
    docs: list[InternalDocRow]
    next_cursor: str | None


@answer
class InternalDocResult(TypedDict):
    doc: InternalDoc


@answer
class InternalDocVersion(TypedDict):
    version: int
    title: str
    path: str
    actor: str
    created_at: str
    note: str
    actor_name: str
    size: int
    current: bool


@answer
class InternalDocVersions(TypedDict):
    doc: str
    versions: list[InternalDocVersion]


@answer
class InternalDocVersionResultVersion(TypedDict):
    version: int
    title: str
    path: str
    body: str
    actor: str
    created_at: str
    note: str
    actor_name: str


@answer
class InternalDocVersionResult(TypedDict):
    version: InternalDocVersionResultVersion


@answer
class LinkedDoc(TypedDict):
    id: str
    title: str
    url: str
    kind: Literal["website", "google_drive", "google_doc", "notion", "github", "other"]
    host: str
    description: str
    added_by: str
    created_at: str
    updated_at: str
    added_by_name: str


@answer
class LinkedDocList(TypedDict):
    linked: list[LinkedDoc]


@answer
class LinkedDocResult(TypedDict):
    linked: LinkedDoc


@answer
class DocSource(TypedDict):
    id: str
    title: str
    url: str
    kind: str
    provider: str
    description: str
    added_by: str
    repo: str
    reference: str
    reference_override: str
    path: str
    status: Literal["link_only", "queued", "preparing", "updating", "ready", "empty", "failed", "access_needed"]
    last_checked_at: str | None
    doc_count: int
    skipped: int
    error_code: str


@answer
class DocSourceList(TypedDict):
    sources: list[DocSource]
    next_cursor: str | None


@answer
class DocSourceResult(TypedDict):
    source: DocSource


@answer
class SourceDocumentListDocuments(TypedDict):
    id: str
    title: str
    path: str
    commit: str


@answer
class SourceDocumentList(TypedDict):
    source: DocSource
    documents: list[SourceDocumentListDocuments]
    next_cursor: str | None


@answer
class ExternalHit(TypedDict):
    type: Literal["external"]
    id: str
    title: str
    path: str
    section: str
    excerpt: str
    score: float
    trust: Literal["untrusted_external"]
    source_id: str
    source_title: str
    source_url: str
    commit: str
    last_checked_at: str | None
    citation_url: str
    collection: str


@answer
class ExternalDocResultDoc(TypedDict):
    id: str
    type: Literal["external"]
    title: str
    path: str
    content: str
    trust: Literal["untrusted_external"]
    source_id: str
    source_title: str
    source_url: str
    commit: str
    last_checked_at: str | None
    citation_url: str
    reference_notice: str


@answer
class ExternalDocResult(TypedDict):
    doc: ExternalDocResultDoc


@answer
class DocsInternalHit(TypedDict):
    type: Literal["internal"]
    id: str
    path: str
    title: str
    excerpt: str
    score: float
    section: NotRequired[str]
    anchor: NotRequired[str]
    collection: NotRequired[str]


@answer
class DocsLinkedHit(TypedDict):
    type: Literal["linked"]
    id: str
    title: str
    url: str
    kind: str
    description: str
    score: float


@answer
class DocsManualHit(TypedDict):
    type: Literal["manual"]
    id: str
    title: str
    path: str
    url: str
    excerpt: str
    score: float
    section: NotRequired[str]
    anchor: NotRequired[str]
    collection: NotRequired[str]


@answer
class DocsSearchResults(TypedDict):
    results: list[Annotated[ExternalHit | DocsInternalHit | DocsLinkedHit | DocsManualHit, ONE_OF]]


@answer
class DocSearch(TypedDict):
    query: str
    results: list[Any]
    has_more: bool
    mode: str


@answer
class Librarian(TypedDict):
    available: bool
    state: str
    bot: str
    name: str
    can_turn_on: bool


@answer
class DocsAsked(TypedDict):
    conversation_id: str
    message_id: str
    results: list[dict[str, Any]]
    """Matching internal, linked and manual docs, as GET /api/v2/docs/search?collection=all"""


@answer
class DocsConversation(TypedDict):
    id: str
    title: str
    created_at: str
    last_message_at: str | None
    closed_at: str | None


@answer
class DocsConversations(TypedDict):
    conversations: list[DocsConversation]
    next_offset: int | None


@answer
class DocsReopened(TypedDict):
    conversation_id: str


@answer
class LibrarianResearchFiled(TypedDict):
    task_id: str
    bot: str
    kind: str
    target: str


@answer
class LibrarianSetupDocs(TypedDict):
    show: bool
    empty: bool
    skipped: bool
    task: dict[str, Any] | None


@answer
class LibrarianSetup(TypedDict):
    available: bool
    docs: LibrarianSetupDocs
