# pyright: strict
"""The answers of the Files routes (backend/openapi_v2.py gathers them)."""

from ..api_contract import ref
from ._base import ACTORS, SCHEMAS, items, merge, obj

SCHEMAS.update(
    {
        "VersionReview": obj(
            {
                "note": "n",
                "comment_id": "n",
                "ask": {"oneOf": [ref("TaskReviewAskView"), {"type": "null"}]},
                "answers": items(ref("ReviewAnswer")),
            }
        ),
        "BotFile": obj(
            {
                "id": "s",
                "bot": "s",
                "title": "s",
                "kind": {
                    "type": "string",
                    "description": "the stored kind (document, spreadsheet, slides, design, image, video, audio, data…); "
                    "the list's `kind` filter takes `library_kind`, not this",
                },
                "library_kind": {
                    "type": "string",
                    "enum": ["page", "document", "image", "data", "media", "other"],
                    "description": "the Library kind, the word `kind=` filters by: page for a page, else from the stored kind",
                },
                "mime": "s",
                "locator": "s",
                "scope": "s",
                "version": "i",
                "state": "s",
                "synced": "b",
                "size": {"type": ["integer", "null"]},
                "name": "n",
                "thumb_blob_id": {
                    "type": ["string", "null"],
                    "description": "set when an image has a small preview at /api/v2/files/{id}/thumb",
                },
                "poster_blob_id": {
                    "type": ["string", "null"],
                    "description": "set when a video has a frame to show at /api/v2/files/{id}/poster",
                },
                "open": {
                    "type": ["object", "null"],
                    "description": "{type: tico|external, url}: "
                    "a Tico route, or the provider's address; null when nothing can be opened",
                },
                "provider": "s",
                "provider_label": "s",
                "note": "s",
                "source": "s",
                "task_id": "n",
                "task_title": "n",
                "working": "b",
                "github_url": "n",
                "actor": "n",
                "action": "n",
                "first_activity_at": "s",
                "last_activity_at": "s",
                "archived": "b",
                "tags": {**items(ref("FileTag")), "description": "the file's details only (getBotFile)"},
                "links": {**items(ref("PageLinkView")), "description": "the file's details only: structured relations"},
                "metadata": {"type": "object", "description": "the file's details only: a team's own fields"},
                "parent": {
                    "oneOf": [obj({"id": "s", "title": "s"}), {"type": "null"}],
                    "description": "the file's details only: the file it was made from, when the caller may read it",
                },
                "may_edit": {"type": "boolean", "description": "the file's details only: may change tags and metadata"},
                "visual_src": {
                    "type": ["string", "null"],
                    "description": "the file's details only, a page: the address it shows live from; null when this "
                    "install cannot show it inline",
                },
                "visual_app": {"type": "boolean", "description": "the file's details only, a page: it shows as an app"},
            },
            required=[
                "id",
                "bot",
                "title",
                "kind",
                "library_kind",
                "locator",
                "scope",
                "version",
                "state",
                "synced",
                "open",
                "working",
                "last_activity_at",
            ],
        ),
        "BotFileList": obj(
            {
                "bot": "s",
                "files": items(ref("BotFile")),
                "total": {
                    "type": ["integer", "null"],
                    "description": "the files the caller sees; null for media=1 or include_total=false",
                },
                "next_cursor": "n",
                "has_more": "b",
                "can_manage": "b",
            },
            required=["bot", "files", "total", "next_cursor", "has_more", "can_manage"],
            actors=ACTORS,
        ),
        "BotFileMentions": obj(
            {
                "bot": "s",
                "files": {
                    "type": "object",
                    "additionalProperties": ref("BotFile"),
                    "description": "{name as sent, trimmed: the file}; a name that is not exactly one file the caller may "
                    "see (none, two or more, or one they may not read) is absent",
                },
            },
            required=["bot", "files"],
        ),
        "BotFileResult": obj({"file": "o", "created": "b"}, required=["file"]),
        # GET /api/v2/files/{fid}/info: the file as its bot's list shows it, with its details (files.Files.info).
        "BotFileShown": obj({"file": ref("BotFile")}),
        "FileTag": obj({"id": "s", "key": "s", "label": "s"}),
        "FileTags": obj({"file": "s", "tags": items(ref("FileTag"))}),
        "FileMetadata": obj({"file": "s", "metadata": {"type": "object"}}),
        "FileActivity": obj({"file": "s", "activity": "a"}, actors=ACTORS),
        # One version as files.Files.versions lists it, newest first; `signed` on a version a signing made.
        "FileVersions": obj(
            {
                "file": "s",
                "versions": items(
                    obj(
                        {
                            "version": "i",
                            "current": "b",
                            "signed": {
                                "oneOf": [obj({"by": "s", "by_name": "s", "at": "s"}), {"type": "null"}],
                                "description": "who signed it in Tico, when a signing made this version",
                            },
                            "name": "s",
                            "size": "i",
                            "mime": "s",
                            "digest": "s",
                            "actor": "s",
                            "created_at": "s",
                            "url": {"type": "string", "description": "where its bytes download from"},
                            "github_url": "n",
                            "width": {"type": ["integer", "null"]},
                            "height": {"type": ["integer", "null"]},
                            "duration_ms": {"type": ["integer", "null"]},
                            "poster_blob_id": "n",
                            "thumb_blob_id": "n",
                            "media_state": {"type": "string", "enum": ["ready", "pending", "none"]},
                        }
                    )
                ),
            }
        ),
        "FileSigning": obj(
            {
                "id": "s",
                "file_id": "s",
                "task_id": "n",
                "signer": {"type": "string", "description": "the person who signed, as an actor id (human:...)"},
                "signer_name": "s",
                "before_version": {"type": "integer", "description": "the version the person signed"},
                "after_version": {"type": "integer", "description": "the version their signing made"},
                "before_sha256": "s",
                "after_sha256": "s",
                "marks": items(obj({"kind": {"enum": ["signature", "text", "date"]}, "page": "i"})),
                "created_at": "s",
                "ip_address": {
                    "type": ["string", "null"],
                    "description": "people only: the address the signing came from",
                },
                "user_agent": {"type": ["string", "null"], "description": "people only: the browser it came from"},
            },
            required=[
                "id",
                "file_id",
                "signer",
                "signer_name",
                "before_version",
                "after_version",
                "before_sha256",
                "after_sha256",
                "marks",
                "created_at",
            ],
        ),
        "FileSignings": obj({"file": "s", "signings": items(ref("FileSigning"))}),
        "FileSigningResult": obj({"file_id": "s", "version": "i", "signing": ref("FileSigning")}),
        "MySignature": obj(
            {"signature": {"oneOf": [obj({"image": "s", "updated_at": "s"}), {"type": "null"}]}},
        ),
        "LibraryFile": obj(
            {
                "id": "s",
                "bot": "s",
                "bot_name": "s",
                "title": "s",
                "kind": "s",
                "library_kind": {"type": "string", "enum": ["page", "document", "image", "data", "media", "other"]},
                "kind_label": "s",
                "version": "i",
                "last_activity_at": "s",
                "archived": "b",
                "page": {"type": ["object", "null"], "description": "{cadence, archived} for a page"},
                "pins": {"type": "array", "description": "Where the file is pinned, when pins exist"},
                "tags": items(ref("FileTag")),
                "links": {**items(ref("PageLinkView")), "maxItems": 5},
                "links_more": "i",
                "writers": items(ref("PageWriter")),
                "may_write": "b",
            },
            required=["id", "bot", "title", "kind", "library_kind", "version", "last_activity_at"],
        ),
        "FileLibrary": obj({"files": items(ref("LibraryFile")), "has_more": "b", "next_cursor": "n"}),
        "FileSearchHit": merge(
            obj(
                {
                    "id": "s",
                    "title": "s",
                    "kind": "s",
                    "library_kind": "s",
                    "bot": "s",
                    "bot_name": "s",
                    "version": "i",
                    "updated_at": "s",
                    "url": "n",
                    "page": "b",
                    "excerpt": "s",
                    "score": "f",
                    "links": {**items(ref("PageLinkView")), "maxItems": 5},
                    "links_more": "i",
                    "writers": items(ref("PageWriter")),
                    "may_write": "b",
                }
            ),
            obj(
                {
                    "tags": items(ref("FileTag")),
                    "page_marks": obj(
                        {"has_app": "b", "live": "b", "approved": "b", "stale_days": {"type": ["integer", "null"]}}
                    ),
                },
                required=[],
            ),
        ),
        "FileSearch": obj({"results": items(ref("FileSearchHit"))}),
        "FileDeleted": obj({"deleted": "s", "versions": "i"}),
    }
)
