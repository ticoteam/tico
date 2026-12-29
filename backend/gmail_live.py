"""Read, organize and send mail in Gmail, without retaining messages on the server.

Callers check mailbox access before asking for a token. Every token comes from the one door, backend/google_tokens.py:
the Workspace key or the person's own Connect Google grant. `send` delivers one frozen email the send queue has already
permitted (backend/modules/channels/mail/email_sending.py `drain`); it never retries. Only the token caches survive a call;
the connector's pure normalizer supplies the same message fields without loading Google client libraries.

Drafts are found again by the Message-ID Tico gave them (`draft_find`, Gmail's `rfc822msgid:` search over drafts), so a
retried draft or automation action finds the draft it made instead of making a second one. A draft is named by its own
id (r-...) or by its message's id, whoever made it (`draft_resolve`), and is changed in place, keeping its id
(`draft_update`). `trash` and `spam` move messages out of the inbox and back; nothing here deletes a message for good.
"""

import base64
import builtins
import json
import uuid
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from . import google_mcp, google_tokens, outbound_http
from . import channel_hooks
from .channel_hooks import MAX_RAW_EMAIL as MAX_RAW
from .store import Problem

BASE = "https://gmail.googleapis.com/gmail/v1/users/"
UPLOAD = "https://gmail.googleapis.com/upload/gmail/v1/users/"
SEND_SECONDS = 60
INLINE_RAW_MAX = 4 * 1024 * 1024  # a bigger email goes up as a multipart upload: a JSON body is capped lower
SECONDS = 10
LIMIT_MAX = 50
WORKERS = 10
HISTORY_MAX = 100  # message ids one history call returns (whole records); the rest wait for the next
HISTORY_PAGES = 20
SCAN_MAX = 20000  # message ids `all_ids` lists
HTTP_MAX_BYTES = 8 * 1024 * 1024
PAGE_MAX_BYTES = 1024 * 1024
OPEN_MAX_BYTES = 12 * 1024 * 1024
OPEN_HTTP_MAX_BYTES = google_mcp.GMAIL_OPEN_HTTP_MAX_BYTES  # Gmail's wire body wraps base64 MIME parts in JSON
PARTIAL_PAGE = "tico-page:"
# A list page's fields. resultSizeEstimate is always there, so a search that finds nothing still has a field to send
# (Gmail answers a mask that leaves nothing with an empty body).
LIST_PAGE_FIELDS = "messages(id),nextPageToken,resultSizeEstimate"
METADATA_HEADERS = ("From", "To", "Cc", "Subject", "Date", "List-Id", "List-Unsubscribe")
MUTABLE_SYSTEM_LABELS = frozenset(("INBOX", "UNREAD", "STARRED", "IMPORTANT"))
PROTECTED_LABELS = frozenset(("TRASH", "SPAM", "SENT", "DRAFT", "DRAFTS"))


def _use_mcp():
    """Whether the current mode + monkeypatch state says to try MCP for reads."""
    return google_mcp.use_mcp("gmail", gmail_call, _ORIGINAL_GMAIL_CALL)


def _use_mcp_send():
    """Whether the current mode + monkeypatch state says to try MCP for sends."""
    return google_mcp.use_mcp("gmail", send_call, _ORIGINAL_SEND_CALL)


def gmail_call(url, *, token, data=None, max_bytes=HTTP_MAX_BYTES, method=None):
    """(status, JSON object), or status 0 when Gmail cannot answer. A call with `data` is a POST unless `method` says
    PUT. Tests replace this function."""
    headers = {"Accept": "application/json", "Authorization": "Bearer " + token}
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    try:
        reply = outbound_http.send(
            method or ("GET" if body is None else "POST"),
            url,
            headers=headers,
            content=body,
            timeout=SECONDS,
            max_bytes=max_bytes,
        )
    except outbound_http.Failed:
        return 0, {}
    if not reply.ok:
        return reply.status, {}
    if max_bytes is not None and len(reply.content) > max_bytes:
        raise Problem("gmail_size", "This Gmail response is too large; open it in Gmail", 502)
    if not reply.content.strip() and reply.status in (200, 204):
        # An empty success is an empty object: a search that finds nothing, read with a `fields` mask, comes back as a
        # 200 with no body at all. Each read checks the fields it needs, so a message or thread missing is refused there.
        return reply.status, {}
    try:
        found = reply.json()
    except (ValueError, UnicodeError):
        return 0, {}
    return (reply.status, found) if isinstance(found, dict) else (0, {})


def gmail_delete_call(url, *, token):
    """The HTTP status of one DELETE, or 0 when Gmail cannot answer. Tests replace this function."""
    try:
        headers = {"Authorization": "Bearer " + token}
        return outbound_http.send("DELETE", url, headers=headers, timeout=SECONDS, max_bytes=0).status
    except outbound_http.Failed:
        return 0


# Saved at module load so _use_mcp() can detect monkeypatching.
_ORIGINAL_GMAIL_CALL = gmail_call


def _call(mailbox, path, token, *, data=None, max_bytes=HTTP_MAX_BYTES, method=None, **query):
    url = BASE + urllib.parse.quote(mailbox, safe="") + "/" + path
    if query:
        url += "?" + urllib.parse.urlencode(query, doseq=True)
    status, body = gmail_call(
        url,
        token=token,
        **({"data": data} if data is not None else {}),
        **({"max_bytes": max_bytes} if max_bytes != HTTP_MAX_BYTES else {}),
        **({"method": method} if method else {}),
    )
    if status in (200, 201, 204) and isinstance(body, dict) and "error" not in body:
        return body
    if status == 400:
        raise Problem("gmail_query", "Gmail refused the query or page token; check it and try again", 422)
    if status in (401, 403):
        verb = "change" if data is not None else "read"
        raise Problem(
            "gmail_refused", f"Gmail refused this {verb}; check the Whole Workspace connection and Gmail access", 403
        )
    if status == 404:
        raise Problem("not_found", "Gmail could not find this mailbox, thread or message", 404)
    if status == 429:
        raise Problem("gmail_unavailable", "Gmail's quota was reached; try again shortly", 503, retryable=True)
    raise Problem("gmail_unavailable", "Gmail did not answer; try again", 502, retryable=True)


def _get(mailbox, path, token, **query):
    return _call(mailbox, path, token, **query)


class _TokenRows(tuple):
    def fetchone(self):
        return self[0] if self else None


class TokenReads:
    """The read interface used by google_tokens and its vault, with no borrowed connection between statements.

    Authority, scopes, sealed grants and key revisions still go through the same token provider. As with store.read(),
    each SELECT sees committed state. Materialize its rows before giving the connection back, including on a cache miss
    that leads to an OAuth exchange. Access tokens stay in the provider's memory cache.
    """

    def __init__(self, store):
        self.store = store
        self.settings = store.settings

    def execute(self, statement, args=()):
        if not statement.lstrip().upper().startswith("SELECT "):
            raise Problem("scope", "A Gmail token read cannot change the database", 500)
        with self.store.read() as c:
            return _TokenRows(c.execute(statement, args))


class Held:
    """A mailbox's read token, taken while a connection was open. Given to these readers in the connection's place, so
    they wait on Gmail with no connection open. It reads this one mailbox and changes nothing."""

    def __init__(self, c, mailbox):
        self.mailbox, self.token = mailbox, _token(c, mailbox)


def _token(c, mailbox, write=False):
    if isinstance(c, Held):
        if write or mailbox != c.mailbox:
            raise Problem("scope", "This Gmail access reads one mailbox", 500)
        return c.token
    return google_tokens.token(c, mailbox, "gmail", write=write)


def _message(raw, *, load_body=None):
    if not isinstance(raw, dict) or not raw.get("id") or not raw.get("threadId"):
        raise Problem("gmail_unavailable", "Gmail returned an incomplete message; try again", 502, retryable=True)
    return channel_hooks.mail().normalize(raw, load_body=load_body)


def _bounded(value, cap):
    if len(json.dumps(value).encode()) > cap:
        raise Problem("gmail_size", "This Gmail response is too large; narrow the search or open it in Gmail", 502)
    return value


def _page_position(cursor, cap):
    """Reuse the provider page size when resuming partway through a Gmail page."""
    if not cursor.startswith(PARTIAL_PAGE):
        return cursor, cap, 0
    size, sep, rest = cursor[len(PARTIAL_PAGE) :].partition(":")
    offset, has_token, token = rest.partition(":")
    if sep and has_token and all(len(n) <= 2 and n.isascii() and n.isdigit() for n in (size, offset)):
        page_size, start = int(size), int(offset)
        if 0 < start < page_size <= LIMIT_MAX:
            return token, page_size, start
    raise Problem("gmail_query", "Invalid Gmail page cursor", 422)


def _continuation(token, page_size, offset):
    return f"{PARTIAL_PAGE}{page_size}:{offset}:{token}"


def _listed_page(key, rows, read, q, next_at):
    """Keep ordered rows within the JSON budget. On overflow the previous cursor points to the omitted row."""
    cursor = next_at(0)
    items = []
    size = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for start in range(0, len(rows), WORKERS):
            for item in pool.map(read, rows[start : start + WORKERS]):
                following = next_at(len(items) + 1)
                item_size = len(json.dumps(item).encode()) + (2 if items else 0)
                envelope = len(json.dumps({key: [], "next_cursor": following, "q": q}).encode())
                if envelope + size + item_size > PAGE_MAX_BYTES:
                    if not items:
                        return _bounded({key: [item], "next_cursor": following, "q": q}, PAGE_MAX_BYTES)
                    return {key: items, "next_cursor": cursor, "q": q}
                items.append(item)
                size += item_size
                cursor = following
    return _bounded({key: items, "next_cursor": cursor, "q": q}, PAGE_MAX_BYTES)


def list(c, mailbox, q="", page_token="", limit=50):
    """One bounded page of metadata, with Gmail's opaque continuation token."""
    cap = min(LIMIT_MAX, max(1, limit))
    token = _token(c, mailbox)
    provider_token, page_size, start = _page_position(page_token, cap)
    query = {"maxResults": page_size, "fields": LIST_PAGE_FIELDS}
    if q:
        query["q"] = q
    if provider_token:
        query["pageToken"] = provider_token
    page = _get(mailbox, "messages", token, **query)
    ids = page.get("messages", [])
    nxt = page.get("nextPageToken") or None
    if (
        not isinstance(ids, builtins.list)
        or len(ids) > page_size
        or any(not isinstance(item, dict) or not item.get("id") for item in ids)
        or (nxt is not None and not isinstance(nxt, str))
    ):
        raise Problem("gmail_unavailable", "Gmail returned an incomplete page; try again", 502, retryable=True)

    def next_at(count):
        offset = start + count
        return _continuation(provider_token, page_size, offset) if 0 < offset < len(ids) else nxt

    return _listed_page(
        "messages",
        [item["id"] for item in ids[start : start + cap]],
        lambda mid: _read_metadata(mailbox, token, mid),
        q,
        next_at,
    )


def _parts_mask(depth):
    inner = "," + _parts_mask(depth - 1) if depth > 1 else ""
    return "parts(mimeType,filename,body/size" + inner + ")"


# A list row reads the parts tree without any part's bytes: format=metadata leaves out `parts`, so every row said it
# had no attachment (a sent email with its PDF listed has_attachment false). Six levels hold mixed > related >
# alternative and a forwarded message inside.
LIST_FIELDS = (
    "id,threadId,labelIds,snippet,internalDate,payload(mimeType,filename,headers,body/size," + _parts_mask(6) + ")"
)
LIST_HEADERS = frozenset(name.lower() for name in METADATA_HEADERS)


def _listed(raw):
    """One message read with LIST_FIELDS, its headers cut to the ones a metadata read gives."""
    payload = raw.get("payload") if isinstance(raw, dict) else None
    if isinstance(payload, dict) and isinstance(payload.get("headers"), builtins.list):
        payload["headers"] = [
            h for h in payload["headers"] if isinstance(h, dict) and str(h.get("name", "")).lower() in LIST_HEADERS
        ]
    return _message(raw)


def _read_metadata(mailbox, token, mid):
    return _listed(
        _get(mailbox, "messages/" + urllib.parse.quote(mid, safe=""), token, format="full", fields=LIST_FIELDS)
    )


def _metadata(mailbox, token, ids):
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        return builtins.list(pool.map(lambda mid: _read_metadata(mailbox, token, mid), ids))


def metadata(c, mailbox, ids):
    """These messages' headers and snippets (no bodies), in the order given; at most LIMIT_MAX."""
    if len(ids) > LIMIT_MAX:
        raise Problem("gmail_size", "Read at most 50 messages at once", 422)
    return _bounded(_metadata(mailbox, _token(c, mailbox), builtins.list(ids)), PAGE_MAX_BYTES)


# The Inbox's Mail lane: a message's sender, subject, date, list, labels and thread, never its snippet or any of its
# body (format=metadata with only these headers, and a field mask that names nothing else).
INBOX_MAX_AGE_DAYS = 45
INBOX_HEADERS = ("From", "Subject", "Date", "List-Id")
INBOX_FIELDS = "id,threadId,labelIds,internalDate,payload/headers"
INBOX_THREAD_FIELDS = f"id,messages({INBOX_FIELDS})"
INBOX_QUERY = f"in:inbox is:unread newer_than:{INBOX_MAX_AGE_DAYS}d -in:sent"
INBOX_THREAD_WORKERS = min(WORKERS, 5)  # threads.get costs 10 Gmail quota units vs 5 for messages.get
_INACTIVE_MAIL_LABELS = frozenset({"DRAFT", "TRASH", "SPAM"})


def _header_map(raw):
    payload = raw.get("payload") if isinstance(raw, dict) else None
    headers = payload.get("headers") if isinstance(payload, dict) else None
    wanted: dict[str, str] = {name.lower(): name for name in INBOX_HEADERS}
    out = {}
    for h in headers if isinstance(headers, builtins.list) else []:
        name = str(h.get("name") or "").lower() if isinstance(h, dict) else ""
        key = wanted.get(name)
        if key is not None and key not in out:
            out[key] = str(h.get("value") or "")[:300]
    return out


def _inbox_message(raw):
    if not isinstance(raw, dict) or not raw.get("id") or not raw.get("threadId"):
        raise Problem("gmail_unavailable", "Gmail returned an incomplete message; try again", 502, retryable=True)
    headers = _header_map(raw)
    labels_found = raw.get("labelIds")
    return {
        "id": str(raw["id"]),
        "thread_id": str(raw["threadId"]),
        "from": headers.get("From", ""),
        "subject": headers.get("Subject", ""),
        "date": headers.get("Date", ""),
        "list_id": headers.get("List-Id", ""),
        "label_ids": [str(x) for x in labels_found] if isinstance(labels_found, builtins.list) else [],
        "internal_date": str(raw.get("internalDate") or ""),
    }


def _msg_ms(m):
    raw = m["internal_date"]
    return int(raw) if raw.isascii() and raw.isdigit() else 0


def inbox_unread(c, mailbox, limit=50, token=None):
    """Unread INBOX messages from the newest `limit` recent (`INBOX_MAX_AGE_DAYS`) unread hits, newest first, each
    {id, thread_id, from, subject, date, list_id, label_ids, internal_date}: headers and labels only, no snippet and no
    body (INBOX_THREAD_FIELDS). Threads whose newest active (non-draft/trash/spam) message is SENT are omitted so
    self-sent emails and threads the owner already replied to do not surface until someone else replies. `token`: one
    the caller already holds for the mailbox, so the call needs no database (`c` may be None)."""
    tk = token or _token(c, mailbox)
    cap = min(LIMIT_MAX, max(1, limit))
    page = _get(
        mailbox,
        "messages",
        tk,
        q=INBOX_QUERY,
        maxResults=cap,
        fields="messages(id,threadId),resultSizeEstimate",
    )
    rows = page.get("messages") or []
    if (
        not isinstance(rows, builtins.list)
        or len(rows) > cap
        or any(not isinstance(r, dict) or not r.get("id") or not r.get("threadId") for r in rows)
    ):
        raise Problem("gmail_unavailable", "Gmail returned an incomplete page; try again", 502, retryable=True)
    thread_ids = builtins.list(dict.fromkeys(str(r["threadId"]) for r in rows))
    if not thread_ids:
        return []

    def one_thread(tid):
        try:
            raw = _get(
                mailbox,
                "threads/" + urllib.parse.quote(tid, safe=""),
                tk,
                format="metadata",
                metadataHeaders=builtins.list(INBOX_HEADERS),
                fields=INBOX_THREAD_FIELDS,
            )
        except Problem as exc:
            if exc.code == "not_found":
                return []
            raise
        raw_msgs = raw.get("messages") if isinstance(raw, dict) else None
        if not isinstance(raw_msgs, builtins.list):
            raise Problem("gmail_unavailable", "Gmail returned an incomplete thread; try again", 502, retryable=True)
        parsed = [_inbox_message(m) for m in raw_msgs]
        active = [(idx, m) for idx, m in enumerate(parsed) if not (_INACTIVE_MAIL_LABELS & set(m["label_ids"]))]
        if not active:
            return []
        _, newest = max(active, key=lambda pair: (_msg_ms(pair[1]), pair[0]))
        if "SENT" in newest["label_ids"]:
            return []
        return [
            m
            for _, m in active
            if "INBOX" in m["label_ids"] and "UNREAD" in m["label_ids"] and "SENT" not in m["label_ids"]
        ]

    with ThreadPoolExecutor(max_workers=INBOX_THREAD_WORKERS) as pool:
        found = [m for batch in pool.map(one_thread, thread_ids) for m in batch]
    return sorted(found, key=lambda m: (_msg_ms(m), m["id"]), reverse=True)


def first(c, mailbox, q):
    """The newest message the query finds, as {id, threadId}, or None: one list call, no message read."""
    page = _get(
        mailbox, "messages", _token(c, mailbox), q=q, maxResults=1, fields="messages(id,threadId),resultSizeEstimate"
    )
    rows = page.get("messages") or []
    if not isinstance(rows, builtins.list) or any(not isinstance(row, dict) or not row.get("id") for row in rows):
        raise Problem("gmail_unavailable", "Gmail returned an incomplete page; try again", 502, retryable=True)
    return {"id": str(rows[0]["id"]), "threadId": str(rows[0].get("threadId") or "")} if rows else None


def thread(c, mailbox, thread_id):
    if _use_mcp():
        try:
            token = _token(c, mailbox)
            result = google_mcp.gmail(
                "get_thread", {"threadId": thread_id, "messageFormat": "FULL_CONTENT"}, token=token, identity=mailbox
            )
            msgs = result.get("messages") if isinstance(result, dict) else None
            if not isinstance(msgs, builtins.list) or not msgs:
                raise google_mcp.McpFallback()
            rest_msgs = [google_mcp.mcp_message_to_rest(m) for m in msgs if isinstance(m, dict)]
            if not rest_msgs:
                raise google_mcp.McpFallback()
            return _bounded(
                sorted((_message(item) for item in rest_msgs), key=lambda item: (item["epoch"], item["id"])),
                OPEN_MAX_BYTES,
            )
        except google_mcp.McpFallback:
            pass
    raw = _get(
        mailbox,
        "threads/" + urllib.parse.quote(thread_id, safe=""),
        _token(c, mailbox),
        format="full",
        max_bytes=OPEN_HTTP_MAX_BYTES,
    )
    messages = raw.get("messages")
    if not isinstance(messages, builtins.list) or not messages:
        raise Problem("gmail_unavailable", "Gmail returned an incomplete thread; try again", 502, retryable=True)
    return _bounded(
        sorted((_message(item) for item in messages), key=lambda item: (item["epoch"], item["id"])), OPEN_MAX_BYTES
    )


def _internal_date_ms(raw) -> int | None:
    """Gmail's millisecond timestamp, independent of the message's Date header."""
    value = raw.get("internalDate")
    if type(value) not in (str, int):
        return None
    try:
        ms = int(value)
    except ValueError:
        return None
    return ms if -(2**63) <= ms < 2**63 else None


def message(c, mailbox, message_id, *, include_provider_time=False, require_original_headers=False):
    if not require_original_headers and _use_mcp():
        try:
            token = _token(c, mailbox)
            result = google_mcp.gmail(
                "get_message", {"messageId": message_id, "messageFormat": "FULL_CONTENT"}, token=token, identity=mailbox
            )
            if not isinstance(result, dict) or not result.get("id"):
                raise google_mcp.McpFallback()
            rest = google_mcp.mcp_message_to_rest(result)
            found = _message(rest)
            if include_provider_time:
                found["provider_timestamp_ms"] = _internal_date_ms(rest)
            return _bounded(found, OPEN_MAX_BYTES)
        except google_mcp.McpFallback:
            pass
    raw = _get(
        mailbox,
        "messages/" + urllib.parse.quote(message_id, safe=""),
        _token(c, mailbox),
        format="full",
        max_bytes=OPEN_HTTP_MAX_BYTES,
    )
    found = _message(raw, load_body=lambda ref: _body_attachment(c, mailbox, message_id, ref))
    if include_provider_time:
        found["provider_timestamp_ms"] = _internal_date_ms(raw)
    return _bounded(found, OPEN_MAX_BYTES)


def sent_timestamp_ms(mailbox, token, message_id, thread_id) -> int | None:
    """Best-effort metadata read after a confirmed send. A read failure cannot undo delivery."""
    try:
        raw = _get(
            mailbox, "messages/" + urllib.parse.quote(message_id, safe=""), token, fields="id,threadId,internalDate"
        )
    except Problem:
        return None
    return _internal_date_ms(raw) if (raw.get("id"), raw.get("threadId")) == (message_id, thread_id) else None


def message_ids(c, mailbox, query, limit=100, token=None):
    """Resolve a bounded selection before changing labels, so paging never sees our own changes. `token`: one the caller
    already holds for the mailbox, so the call needs no database (`c` may be None)."""
    cap = min(500, max(1, limit))
    tk, ids, seen_pages, cursor = token or _token(c, mailbox), [], set(), ""
    while len(ids) < cap:
        params = {"q": query, "maxResults": cap - len(ids), "fields": LIST_PAGE_FIELDS}
        if cursor:
            params["pageToken"] = cursor
        page = _get(mailbox, "messages", tk, **params)
        rows, cursor = page.get("messages", []), page.get("nextPageToken") or ""
        if (
            not isinstance(rows, builtins.list)
            or len(rows) > cap - len(ids)
            or any(
                not isinstance(row, dict)
                or not isinstance(row.get("id"), str)
                or not row["id"]
                or not row["id"].isascii()
                or len(row["id"]) > 128
                for row in rows
            )
            or not isinstance(cursor, str)
            or cursor in seen_pages
        ):
            raise Problem("gmail_unavailable", "Gmail returned an incomplete page; try again", 502)
        ids.extend(row["id"] for row in rows if row["id"] not in ids)
        if not cursor:
            break
        seen_pages.add(cursor)
        if len(seen_pages) >= 500:
            raise Problem("gmail_unavailable", "Gmail paging did not finish; narrow the query", 502)
    return ids


def profile(c, mailbox):
    """The mailbox's current Gmail history id: where a first watch starts following it."""
    found = _get(mailbox, "profile", _token(c, mailbox), fields="historyId").get("historyId")
    if not isinstance(found, (str, int)) or not str(found).isdigit():
        raise Problem("gmail_unavailable", "Gmail returned an incomplete profile; try again", 502, retryable=True)
    return str(found)


def history(c, mailbox, start, limit=HISTORY_MAX):
    """The history records since history id `start`, oldest first, as [(record id, [message ids added])], and the
    newest history id once every record was returned (None when more wait). A record is never split: records are added
    until they hold `limit` message ids, so a record of more than `limit` messages comes whole, alone. The caller
    saves a record's id once it has heard all its messages. An expired `start` is Problem `not_found` (404)."""
    token, records, cursor, count, pages = _token(c, mailbox), [], "", 0, 0
    while True:
        query = {"startHistoryId": start, "historyTypes": "messageAdded", "maxResults": 500}
        if cursor:
            query["pageToken"] = cursor
        page = _get(mailbox, "history", token, **query)
        rows, cursor, newest = page.get("history") or [], page.get("nextPageToken") or "", page.get("historyId")
        if not isinstance(rows, builtins.list) or not isinstance(cursor, str):
            raise Problem("gmail_unavailable", "Gmail returned an incomplete history; try again", 502, retryable=True)
        for row in rows:
            if not isinstance(row, dict) or not str(row.get("id") or "").isdigit():
                raise Problem(
                    "gmail_unavailable", "Gmail returned an incomplete history; try again", 502, retryable=True
                )
            if records and count >= limit:
                return records, None
            added = row.get("messagesAdded")
            ids = []
            for item in added if isinstance(added, builtins.list) else ():
                mid = ((item or {}).get("message") or {}).get("id") if isinstance(item, dict) else None
                if isinstance(mid, str) and mid and mid not in ids:
                    ids.append(mid)
            records.append((str(row["id"]), ids))
            count += len(ids)
        pages += 1
        if not cursor:
            newest = str(newest or "")
            return records, newest if newest.isdigit() else None
        if pages >= HISTORY_PAGES:
            return records, None


def all_ids(c, mailbox, query, cap=SCAN_MAX):
    """Every message id the query finds, newest first (Gmail's order), paging through: at most `cap`."""
    token, ids, cursor, seen = _token(c, mailbox), [], "", set()
    while len(ids) < cap:
        params = {"q": query, "maxResults": 500, "fields": LIST_PAGE_FIELDS}
        if cursor:
            params["pageToken"] = cursor
        page = _get(mailbox, "messages", token, **params)
        rows, cursor = page.get("messages") or [], page.get("nextPageToken") or ""
        if (
            not isinstance(rows, builtins.list)
            or any(not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] for row in rows)
            or not isinstance(cursor, str)
            or cursor in seen
        ):
            raise Problem("gmail_unavailable", "Gmail returned an incomplete page; try again", 502, retryable=True)
        ids.extend(row["id"] for row in rows)
        if not cursor:
            break
        seen.add(cursor)
    return ids[:cap]


def label_total(c, mailbox, label_id, token=None):
    """How many messages carry this label now (Gmail's own count; nothing is listed). `token`: one the caller already
    holds for the mailbox, so the call needs no database (`c` may be None)."""
    found = _get(
        mailbox,
        "labels/" + urllib.parse.quote(label_id, safe=""),
        token or _token(c, mailbox),
        fields="messagesTotal",
    ).get("messagesTotal", 0)
    return found if isinstance(found, int) and found >= 0 else 0


def labels(c, mailbox, token=None):
    """The mailbox's labels. `token` as for label_total."""
    if _use_mcp():
        try:
            tk = token or _token(c, mailbox)
            result = google_mcp.gmail("list_labels", {}, token=tk, identity=mailbox)
            mcp_labels = result.get("labels") if isinstance(result, dict) else None
            if isinstance(mcp_labels, builtins.list):
                rows = []
                for lb in mcp_labels:
                    if not isinstance(lb, dict):
                        continue
                    lid = str(lb.get("labelId") or lb.get("id") or "")
                    lname = str(lb.get("name") or "")
                    if not lid or not lname:
                        continue
                    lb_type = str(lb.get("labelType") or lb.get("type") or "user").lower()
                    if lb_type not in ("user", "system"):
                        lb_type = "system" if lid.isupper() else "user"
                    rows.append({"id": lid, "name": lname, "type": lb_type})
                if rows:
                    return rows
            raise google_mcp.McpFallback()
        except google_mcp.McpFallback:
            pass
    rows = _get(mailbox, "labels", token or _token(c, mailbox)).get("labels")
    if not isinstance(rows, builtins.list) or any(
        not isinstance(row, dict)
        or not isinstance(row.get("id"), str)
        or not row["id"]
        or not isinstance(row.get("name"), str)
        or not row["name"]
        or row.get("type") not in ("user", "system")
        for row in rows
    ):
        raise Problem("gmail_unavailable", "Gmail returned incomplete labels; try again", 502)
    return rows


def resolve_label(c, mailbox, name, *, create=False):
    """Only the label action may create; system labels always pass the same allowlist."""
    if name.upper() in PROTECTED_LABELS:
        raise Problem("gmail_label", "Tico may not change this Gmail system label", 422)
    rows = labels(c, mailbox)
    for row in rows:
        if name in (row["name"], row["id"]) or (row["type"] == "system" and name.upper() == row["id"]):
            if row["type"] != "user" and row["id"] not in MUTABLE_SYSTEM_LABELS:
                raise Problem("gmail_label", "Tico may not change this Gmail system label", 422)
            return row["id"]
    if not create:
        raise Problem("not_found", "Gmail could not find this label", 404)
    token = _token(c, mailbox, write=True)
    row = _call(mailbox, "labels", token, data={"name": name})
    if not row.get("id") or row.get("type") != "user":
        raise Problem("gmail_unavailable", "Gmail returned an incomplete label; try again", 502)
    return row["id"]


def organize(c, mailbox, ids, add=(), remove=()):
    """Change only safe system labels or verified user-label IDs. Trash and spam are `trash` and `spam`."""
    changes = set(add) | set(remove)
    if changes & PROTECTED_LABELS:
        raise Problem("gmail_label", "Tico may not change this Gmail system label", 422)
    unknown = changes - MUTABLE_SYSTEM_LABELS
    if unknown and not unknown <= {row["id"] for row in labels(c, mailbox) if row["type"] == "user"}:
        raise Problem("gmail_label", "Tico may only change INBOX, UNREAD, STARRED, IMPORTANT or user labels", 422)
    if not ids:
        return
    remaining = builtins.list(ids)
    if _use_mcp():
        try:
            token = _token(c, mailbox, write=True)
            add_list = builtins.list(add)
            remove_list = builtins.list(remove)
            for idx, mid in enumerate(remaining):
                args = {"messageId": mid}
                if add_list:
                    args["addLabelIds"] = add_list
                if remove_list:
                    args["removeLabelIds"] = remove_list
                try:
                    google_mcp.gmail("update_message_labels", args, token=token, identity=mailbox)
                except Problem as exc:
                    # Gmail MCP may reject specific label updates (e.g. removing INBOX) with an RPC/HTTP error
                    # without a policy, approval, auth, not_found or quota reason; in auto mode, fall back to REST.
                    if google_mcp.mode() == "auto" and exc.code == "google_mcp_error":
                        remaining = remaining[idx:]
                        raise google_mcp.McpFallback() from None
                    raise
            return
        except google_mcp.McpFallback:
            pass
    token = _token(c, mailbox, write=True)
    for start in range(0, len(remaining), 1000):
        _call(
            mailbox,
            "messages/batchModify",
            token,
            data={
                "ids": remaining[start : start + 1000],
                "addLabelIds": builtins.list(add),
                "removeLabelIds": builtins.list(remove),
            },
        )


def spam(c, mailbox, ids, restore=False):
    """Report these messages as spam (out of the inbox), or with `restore` bring them back to the inbox. Gmail keeps
    spam 30 days; nothing here deletes."""
    remaining = builtins.list(ids)
    if _use_mcp():
        try:
            token = _token(c, mailbox, write=True)
            tool = "unmark_message_spam" if restore else "mark_message_spam"
            for idx, mid in enumerate(remaining):
                try:
                    google_mcp.gmail(tool, {"messageId": mid}, token=token, identity=mailbox)
                except Problem as exc:
                    if google_mcp.mode() == "auto" and exc.code == "google_mcp_error":
                        remaining = remaining[idx:]
                        raise google_mcp.McpFallback() from None
                    raise
            return
        except google_mcp.McpFallback:
            pass
    for start in range(0, len(remaining), 1000):
        _call(
            mailbox,
            "messages/batchModify",
            _token(c, mailbox, write=True),
            data={
                "ids": remaining[start : start + 1000],
                "addLabelIds": ["INBOX"] if restore else ["SPAM"],
                "removeLabelIds": ["SPAM"] if restore else ["INBOX"],
            },
        )


def trash(c, mailbox, ids, restore=False):
    """Move these messages to Gmail's Trash, or with `restore` back out of it. Gmail has no batch call for either and
    keeps a trashed message 30 days; nothing here deletes one for good."""
    if not ids:
        return
    if _use_mcp():
        try:
            token = _token(c, mailbox, write=True)
            tool = "untrash_message" if restore else "trash_message"
            for mid in ids:
                google_mcp.gmail(tool, {"messageId": mid}, token=token, identity=mailbox)
            return
        except google_mcp.McpFallback:
            pass
    token, verb = _token(c, mailbox, write=True), "/untrash" if restore else "/trash"

    def one(mid):
        _call(mailbox, "messages/" + urllib.parse.quote(mid, safe="") + verb, token, data={})

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        builtins.list(pool.map(one, ids))


def thread_message_ids(c, mailbox, thread_ids):
    """Every message id of these threads, in order, drafts left out (Gmail files no label on a draft, and an unsent
    reply is the person's): what an action on whole threads changes, however many there are."""
    token, ids = _token(c, mailbox), []
    for tid in thread_ids:
        rows = _get(
            mailbox,
            "threads/" + urllib.parse.quote(tid, safe=""),
            token,
            format="minimal",
            fields="messages(id,labelIds)",
        ).get("messages")
        if not isinstance(rows, builtins.list) or any(not isinstance(r, dict) or not r.get("id") for r in rows):
            raise Problem("gmail_unavailable", "Gmail returned an incomplete thread; try again", 502, retryable=True)
        ids.extend(str(r["id"]) for r in rows if "DRAFT" not in (r.get("labelIds") or []) and str(r["id"]) not in ids)
    return ids


LABEL_COUNTS = ("messagesTotal", "messagesUnread", "threadsTotal", "threadsUnread")


def labels_counted(c, mailbox):
    """Every label with Gmail's own counts: [{id, name, type, messages_total, messages_unread, threads_total,
    threads_unread}], system labels first."""
    if _use_mcp():
        try:
            tk = _token(c, mailbox)
            result = google_mcp.gmail("list_labels", {}, token=tk, identity=mailbox)
            mcp_labels = result.get("labels") if isinstance(result, dict) else None
            if isinstance(mcp_labels, builtins.list):
                out = []
                for lb in mcp_labels:
                    if not isinstance(lb, dict):
                        continue
                    lid = str(lb.get("labelId") or lb.get("id") or "")
                    lname = str(lb.get("name") or "")
                    if not lid or not lname:
                        continue
                    lb_type = str(lb.get("labelType") or lb.get("type") or "user").lower()
                    if lb_type not in ("user", "system"):
                        lb_type = "system" if lid.isupper() else "user"
                    mt = lb.get("messagesTotal")
                    mu = lb.get("messagesUnread")
                    tt = lb.get("threadsTotal")
                    tu = lb.get("threadsUnread")
                    out.append(
                        {
                            "id": lid,
                            "name": lname,
                            "type": lb_type,
                            "messages_total": mt if isinstance(mt, int) and mt >= 0 else 0,
                            "messages_unread": mu if isinstance(mu, int) and mu >= 0 else 0,
                            "threads_total": tt if isinstance(tt, int) and tt >= 0 else 0,
                            "threads_unread": tu if isinstance(tu, int) and tu >= 0 else 0,
                        }
                    )
                if out:
                    return sorted(out, key=lambda row: (row["type"] != "system", str(row["name"]).lower()))
            raise google_mcp.McpFallback()
        except google_mcp.McpFallback:
            pass
    rows, token = labels(c, mailbox), _token(c, mailbox)

    def one(row):
        found = _get(mailbox, "labels/" + urllib.parse.quote(row["id"], safe=""), token, fields=",".join(LABEL_COUNTS))
        counts = {
            "messages_total": found.get("messagesTotal"),
            "messages_unread": found.get("messagesUnread"),
            "threads_total": found.get("threadsTotal"),
            "threads_unread": found.get("threadsUnread"),
        }
        return {
            "id": row["id"],
            "name": row["name"],
            "type": row["type"],
            **{k: v if isinstance(v, int) and v >= 0 else 0 for k, v in counts.items()},
        }

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        out = builtins.list(pool.map(one, rows))
    return sorted(out, key=lambda row: (row["type"] != "system", row["name"].lower()))


def user_label(c, mailbox, name_or_id):
    """The user label named or numbered so, as {id, name, type}; a system label is refused, a missing one not_found."""
    for row in labels(c, mailbox):
        if name_or_id in (row["name"], row["id"]):
            if row["type"] != "user":
                raise Problem("gmail_label", "Tico changes only your own labels, never Gmail's system labels", 422)
            return row
    raise Problem("not_found", "Gmail could not find this label", 404)


def label_create(c, mailbox, name):
    """The user label of this name, made when missing: {id, name, type, created}. Asked again, it is found."""
    for row in labels(c, mailbox):
        if row["name"] == name or (row["type"] == "system" and name.upper() == row["id"]):
            if row["type"] != "user":
                raise Problem("gmail_label", "This is a Gmail system label; choose another name", 422)
            return {"id": row["id"], "name": row["name"], "type": "user", "created": False}
    if _use_mcp():
        try:
            token = _token(c, mailbox, write=True)
            result = google_mcp.gmail("create_label", {"displayName": name}, token=token, identity=mailbox)
            if isinstance(result, dict) and (result.get("labelId") or result.get("id")):
                return {
                    "id": str(result.get("labelId") or result["id"]),
                    "name": str(result.get("name") or name),
                    "type": "user",
                    "created": True,
                }
            raise google_mcp.McpFallback()
        except google_mcp.McpFallback:
            pass
    row = _call(mailbox, "labels", _token(c, mailbox, write=True), data={"name": name})
    if not row.get("id") or row.get("type") != "user":
        raise Problem("gmail_unavailable", "Gmail returned an incomplete label; try again", 502)
    return {"id": str(row["id"]), "name": str(row["name"]), "type": "user", "created": True}


def label_rename(c, mailbox, label_id, name):
    if _use_mcp():
        try:
            token = _token(c, mailbox, write=True)
            result = google_mcp.gmail(
                "update_label", {"labelId": label_id, "displayName": name}, token=token, identity=mailbox
            )
            if isinstance(result, dict) and (result.get("labelId") or result.get("id")):
                return {
                    "id": str(result.get("labelId") or result["id"]),
                    "name": str(result.get("name") or name),
                    "type": "user",
                }
            raise google_mcp.McpFallback()
        except google_mcp.McpFallback:
            pass
    row = _call(
        mailbox,
        "labels/" + urllib.parse.quote(label_id, safe=""),
        _token(c, mailbox, write=True),
        data={"name": name},
        method="PATCH",
    )
    if not row.get("id"):
        raise Problem("gmail_unavailable", "Gmail returned an incomplete label; try again", 502)
    return {"id": str(row["id"]), "name": str(row.get("name") or name), "type": "user"}


def label_delete(c, mailbox, label_id):
    """Delete a user label: Gmail takes it off its messages and keeps the messages. True when deleted, False when it
    was already gone."""
    url = BASE + urllib.parse.quote(mailbox, safe="") + "/labels/" + urllib.parse.quote(label_id, safe="")
    status = gmail_delete_call(url, token=_token(c, mailbox, write=True))
    if status in (200, 204):
        return True
    if status == 404:
        return False
    if status in (401, 403):
        raise Problem("gmail_refused", "Gmail refused this change; check the connection and Gmail access", 403)
    raise Problem("gmail_unavailable", "Gmail did not answer; try again", 502, retryable=True)


def send_call(url, *, token, body, content_type, method=None):
    """(status, JSON object) for one messages.send or large drafts.create (POST) or drafts.update (PUT), or status 0
    when Gmail did not answer. Tests replace this."""
    headers = {"Accept": "application/json", "Content-Type": content_type, "Authorization": "Bearer " + token}
    try:
        reply = outbound_http.send(
            method or "POST", url, headers=headers, content=body, timeout=SEND_SECONDS, max_bytes=HTTP_MAX_BYTES
        )
    except outbound_http.Failed:
        return 0, {}
    if not reply.ok:
        return reply.status, {}
    try:
        found = json.loads(reply.content[:HTTP_MAX_BYTES])
    except (ValueError, UnicodeError):
        return reply.status, {}
    return reply.status, found if isinstance(found, dict) else {}


_ORIGINAL_SEND_CALL = send_call


_MCP_ATTACHMENT_MAX = 25 * 1024 * 1024  # 25 MB per Gmail


def _parse_mime_for_mcp(raw_b64, *, mailbox="", preserve_headers=False):
    """Parse base64url MIME into MCP send_message / create_draft args.

    Returns a dict of {to, cc, bcc, subject, body, htmlBody, attachments} or raises McpFallback
    when the MIME uses features MCP cannot express (custom From alias, inline CID references without
    an attachment). Sends can require the original headers to survive conversion."""
    import email
    import email.policy
    import email.utils

    padded = raw_b64.replace("-", "+").replace("_", "/")
    try:
        mime_bytes = base64.b64decode(padded + "=" * (-len(padded) % 4))
    except (ValueError, TypeError):
        raise google_mcp.McpFallback() from None
    msg = email.message_from_bytes(mime_bytes, policy=email.policy.default)
    if preserve_headers:
        represented = {
            "from",
            "to",
            "cc",
            "bcc",
            "subject",
            "mime-version",
            "content-type",
            "content-transfer-encoding",
        }
        if any(name.lower() not in represented for name in msg.keys()):
            raise google_mcp.McpFallback()
    if mailbox and msg["From"]:
        from_pairs = email.utils.getaddresses([str(msg["From"])])
        if from_pairs:
            from_addr = from_pairs[0][1].lower()
            if from_addr and from_addr != mailbox.strip().lower():
                raise google_mcp.McpFallback()
    args: dict[str, object] = {}

    def _addrs(header):
        raw_val = msg[header]
        if not raw_val:
            return []
        pairs = email.utils.getaddresses([str(raw_val)])
        return [addr for _name, addr in pairs if addr]

    to = _addrs("To")
    cc = _addrs("Cc")
    bcc = _addrs("Bcc")
    if to:
        args["to"] = to
    if cc:
        args["cc"] = cc
    if bcc:
        args["bcc"] = bcc
    if msg["Subject"]:
        args["subject"] = str(msg["Subject"])
    plain = msg.get_body(preferencelist=("plain",))
    html = msg.get_body(preferencelist=("html",))
    if plain:
        content = plain.get_content()
        if isinstance(content, str):
            args["body"] = content
    if html:
        content = html.get_content()
        if isinstance(content, str):
            args["htmlBody"] = content
    attachments: builtins.list[dict[str, object]] = []
    if msg.is_multipart():
        for part in msg.walk():
            cd = str(part.get("Content-Disposition") or "")
            if "attachment" not in cd and "inline" not in cd:
                continue
            payload_bytes = part.get_payload(decode=True)
            if not isinstance(payload_bytes, bytes):
                continue
            if len(payload_bytes) > _MCP_ATTACHMENT_MAX:
                raise google_mcp.McpFallback()
            fname = part.get_filename() or "attachment"
            mime_type = part.get_content_type() or "application/octet-stream"
            is_inline = "inline" in cd
            att: dict[str, object] = {
                "content": base64.b64encode(payload_bytes).decode(),
                "filename": fname,
                "mimeType": mime_type,
            }
            if is_inline:
                att["inline"] = True
            attachments.append(att)
    if attachments:
        args["attachments"] = attachments
    if not args.get("to") and not args.get("cc") and not args.get("bcc"):
        raise google_mcp.McpFallback()
    return args


def _upload_body(raw, meta):
    """(body, content type) of a Gmail multipart upload: the `meta` JSON, then the MIME of `raw` (base64url)."""
    padded = raw.replace("-", "+").replace("_", "/")
    mime = base64.b64decode(padded + "=" * (-len(padded) % 4))
    boundary = "tico-" + uuid.uuid4().hex
    body = (
        b"--"
        + boundary.encode()
        + b"\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
        + json.dumps(meta).encode()
        + b"\r\n--"
        + boundary.encode()
        + b"\r\nContent-Type: message/rfc822\r\n\r\n"
        + mime
        + b"\r\n--"
        + boundary.encode()
        + b"--"
    )
    return body, "multipart/related; boundary=" + boundary


def send(mailbox, token, raw, thread_id=""):
    """Send frozen MIME once and return (state, Gmail message id, detail, confirmed thread id).
    A provider refusal is failed. Without confirmation, delivery is unknown and is never retried."""
    if _use_mcp_send():
        try:
            args = _parse_mime_for_mcp(raw, mailbox=mailbox, preserve_headers=True)
            if thread_id:
                args["replyThreadId"] = thread_id
            result = google_mcp.gmail(
                "send_message", args, token=token, identity=mailbox, fallback_on_transport_error=False
            )
            message_id = result.get("id") if isinstance(result, dict) else None
            if isinstance(message_id, str) and message_id.strip():
                confirmed = result.get("threadId")
                return (
                    "sent",
                    message_id[:200],
                    "sent",
                    confirmed if isinstance(confirmed, str) else "",
                )
            return "unknown", "", "Gmail did not confirm delivery", ""
        except Problem:
            return "unknown", "", "Gmail did not confirm delivery", ""
        except google_mcp.McpFallback:
            pass
    path = urllib.parse.quote(mailbox, safe="") + "/messages/send"
    if len(raw) <= INLINE_RAW_MAX:
        body = {"raw": raw, **({"threadId": thread_id} if thread_id else {})}
        status, found = send_call(
            BASE + path, token=token, body=json.dumps(body).encode(), content_type="application/json"
        )
    else:
        body, content_type = _upload_body(raw, {"threadId": thread_id} if thread_id else {})
        status, found = send_call(
            UPLOAD + path + "?uploadType=multipart", token=token, body=body, content_type=content_type
        )
    if status in (200, 201) and found.get("id"):
        confirmed = found.get("threadId")
        return (
            "sent",
            str(found["id"])[:200],
            "sent",
            confirmed if isinstance(confirmed, str) else "",
        )
    if 400 <= status < 500:
        return "failed", "", f"Gmail refused the email (HTTP {status}); nothing was sent", ""
    return "unknown", "", "Gmail did not confirm delivery", ""


def payload(c, mailbox, message_id, *, max_bytes=HTTP_MAX_BYTES):
    """The message parts tree, which can include inline attachment data."""
    raw = _call(
        mailbox,
        "messages/" + urllib.parse.quote(message_id, safe=""),
        _token(c, mailbox),
        max_bytes=max_bytes,
        format="full",
    )
    if not isinstance(raw, dict) or not raw.get("id"):
        raise Problem("gmail_unavailable", "Gmail returned an incomplete message; try again", 502, retryable=True)
    return raw


def raw_message(c, mailbox, message_id):
    """The message's own bytes (format raw): what a DKIM check reads."""
    if _use_mcp():
        try:
            token = _token(c, mailbox)
            result = google_mcp.gmail(
                "get_message", {"messageId": message_id, "messageFormat": "RAW"}, token=token, identity=mailbox
            )
            raw_data = result.get("raw") if isinstance(result, dict) else None
            if isinstance(raw_data, str) and raw_data:
                padded = raw_data.replace("-", "+").replace("_", "/")
                try:
                    return base64.b64decode(padded + "=" * (-len(padded) % 4))
                except (ValueError, TypeError):
                    pass
            raise google_mcp.McpFallback()
        except google_mcp.McpFallback:
            pass
    found = _get(mailbox, "messages/" + urllib.parse.quote(message_id, safe=""), _token(c, mailbox), format="raw").get(
        "raw"
    )
    if not isinstance(found, str) or not found:
        raise Problem("gmail_unavailable", "Gmail returned no raw message; try again", 502, retryable=True)
    try:
        return base64.urlsafe_b64decode(found + "=" * (-len(found) % 4))
    except (ValueError, TypeError) as bad:
        raise Problem("gmail_unavailable", "Gmail returned an unreadable message", 502) from bad


def attachment(c, mailbox, message_id, attachment_id, *, max_bytes=None):
    """One Gmail attachment's base64url data and size."""
    found = _call(
        mailbox,
        "messages/"
        + urllib.parse.quote(message_id, safe="")
        + "/attachments/"
        + urllib.parse.quote(attachment_id, safe=""),
        _token(c, mailbox),
        max_bytes=max_bytes,
    )
    data, size = found.get("data"), found.get("size")
    if not isinstance(data, str):
        raise Problem("gmail_unavailable", "Gmail returned an attachment without data; try again", 502, retryable=True)
    return {"data": data, "size": size if isinstance(size, int) and size >= 0 else 0}


def _body_attachment(c, mailbox, message_id, ref):
    try:
        return attachment(c, mailbox, message_id, ref, max_bytes=HTTP_MAX_BYTES)
    except Problem as exc:
        if exc.code != "gmail_size" and exc.status not in (404, 422):
            raise
        # The message may still have an alternative body. A permanently unreadable part cannot hold the mail cursor.
        return None


def _draft(found):
    message = found.get("message") if isinstance(found, dict) else None
    if not isinstance(message, dict) or not found.get("id") or not message.get("id"):
        raise Problem("gmail_unavailable", "Gmail returned an incomplete draft; try again", 502, retryable=True)
    return {"id": str(found["id"]), "message": str(message["id"]), "thread": str(message.get("threadId") or "")}


def draft_find(c, mailbox, message_id):
    """The draft whose Message-ID header is `message_id` (with its angle brackets), as {id, message, thread}, or None."""
    page = _get(mailbox, "drafts", _token(c, mailbox), q="rfc822msgid:" + message_id.strip("<>"), maxResults=1)
    rows = page.get("drafts") or []
    if not isinstance(rows, builtins.list):
        raise Problem("gmail_unavailable", "Gmail returned an incomplete page; try again", 502, retryable=True)
    return _draft(rows[0]) if rows else None


def signature(c, mailbox):
    """The HTML signature Gmail adds for the mailbox's own address (Gmail's settings), or "" when it has none."""
    found = _get(mailbox, "settings/sendAs/" + urllib.parse.quote(mailbox, safe=""), _token(c, mailbox))
    value = found.get("signature") if isinstance(found, dict) else None
    return value.strip() if isinstance(value, str) else ""


def draft_get(c, mailbox, draft_id):
    """The draft with this id as {id, message, thread}, or None when Gmail has no draft by that id (a message id
    Gmail refuses as a draft id included)."""
    if _use_mcp():
        try:
            token = _token(c, mailbox)
            result = google_mcp.gmail(
                "get_draft", {"draftId": draft_id, "messageFormat": "MINIMAL"}, token=token, identity=mailbox
            )
            if isinstance(result, dict) and result.get("id"):
                return _draft(google_mcp.mcp_draft_to_rest(result))
            return None
        except google_mcp.McpFallback:
            pass
        except Problem as missing:
            # Google refuses a message id as a draft id with INVALID_ARGUMENT; any other tool error is not an answer.
            refused_id = missing.code == "google_mcp_error" and missing.extra.get("mcp_status") == "INVALID_ARGUMENT"
            if missing.code in ("not_found", "gmail_query") or refused_id:
                return None
            raise
    try:
        found = _get(mailbox, "drafts/" + urllib.parse.quote(draft_id, safe=""), _token(c, mailbox), format="minimal")
    except Problem as missing:
        if missing.code in ("not_found", "gmail_query"):
            return None
        raise
    return _draft(found)


DRAFT_PAGE = 500  # drafts one list call returns (Gmail's most)
DRAFT_PAGES = 1000  # pages of ids a lookup by message or thread reads before it refuses (half a million drafts)


def _draft_page(c, mailbox, q="", page_token="", limit=None):
    """One page of drafts as [{id, message, thread}], and Gmail's continuation token or None."""
    limit = limit or DRAFT_PAGE
    query = {"maxResults": limit, "fields": "drafts(id,message(id,threadId)),nextPageToken"}
    if q:
        query["q"] = q
    if page_token:
        query["pageToken"] = page_token
    page = _get(mailbox, "drafts", _token(c, mailbox), **query)
    rows, nxt = page.get("drafts") or [], page.get("nextPageToken") or None
    if not isinstance(rows, builtins.list) or len(rows) > limit or (nxt is not None and not isinstance(nxt, str)):
        raise Problem("gmail_unavailable", "Gmail returned an incomplete page; try again", 502, retryable=True)
    return [_draft(row) for row in rows], nxt


def draft_scan(c, mailbox, wanted, q="", enough=None):
    """The drafts `wanted({id, message, thread})` keeps, newest first, paging through every draft (ids only) until
    `enough(found)` says to stop or Gmail has no more. A mailbox past DRAFT_PAGES pages is refused, never cut short."""
    found, cursor, seen = [], "", set()
    for _ in range(DRAFT_PAGES):
        rows, cursor = _draft_page(c, mailbox, q, cursor)
        found.extend(row for row in rows if wanted(row))
        if not cursor or (enough and enough(found)):
            return found
        if cursor in seen:
            break
        seen.add(cursor)
    raise Problem("gmail_size", "This mailbox has too many drafts to look through; find the draft in Gmail", 502)


def draft_resolve(c, mailbox, ident):
    """The draft named by its own id or by its message's id, as {id, message, thread}; None when neither names one.
    Any draft in the mailbox counts, whoever made it."""
    return draft_get(c, mailbox, ident) or next(
        iter(draft_scan(c, mailbox, lambda row: row["message"] == ident, enough=bool)), None
    )


def draft_ids(c, mailbox, message_ids):
    """{message id: draft id} for those of these messages that are drafts."""
    wanted = set(message_ids)
    if not wanted:
        return {}
    rows = draft_scan(c, mailbox, lambda row: row["message"] in wanted, enough=lambda found: len(found) >= len(wanted))
    return {row["message"]: row["id"] for row in rows}


DRAFT_FIELDS = "id,message(" + LIST_FIELDS + ")"


def drafts(c, mailbox, q="", thread="", page_token="", limit=50):
    """One bounded page of drafts, newest first: each its draft id with its message's headers, snippet and attachment
    names. `thread` keeps the drafts in that thread: every draft is looked through for them, and the cursor is how
    many of them came before."""
    cap = min(LIMIT_MAX, max(1, limit))
    if thread:
        matched = draft_scan(c, mailbox, lambda row: row["thread"] == thread, q)
        start = int(page_token) if page_token.isdigit() else 0
        rows = matched

        def next_at(count):
            offset = start + count
            return str(offset) if offset < len(rows) else None
    else:
        provider_token, page_size, start = _page_position(page_token, cap)
        rows, nxt = _draft_page(c, mailbox, q, provider_token, page_size)

        def next_at(count):
            offset = start + count
            return _continuation(provider_token, page_size, offset) if 0 < offset < len(rows) else nxt

    token = _token(c, mailbox)

    def one(row):
        found = _get(
            mailbox, "drafts/" + urllib.parse.quote(row["id"], safe=""), token, format="full", fields=DRAFT_FIELDS
        )
        return {"draft": row["id"], **_listed(found.get("message"))}

    return _listed_page("drafts", rows[start : start + cap], one, q, next_at)


def draft_message(c, mailbox, draft_id):
    """A draft's message read whole, with `draft` its id; None when Gmail has no draft by that id."""
    try:
        found = _get(
            mailbox,
            "drafts/" + urllib.parse.quote(draft_id, safe=""),
            _token(c, mailbox),
            format="full",
            max_bytes=OPEN_HTTP_MAX_BYTES,
        )
    except Problem as missing:
        if missing.code in ("not_found", "gmail_query"):
            return None
        raise
    return {"draft": str(found.get("id") or draft_id), **_bounded(_message(found.get("message")), OPEN_MAX_BYTES)}


def _draft_upload(url, token, raw, meta, method=None):
    """A draft over INLINE_RAW_MAX (an email with files) goes up as a multipart upload, as a large send does."""
    body, content_type = _upload_body(raw, meta)
    status, found = send_call(
        url + "?uploadType=multipart",
        token=token,
        body=body,
        content_type=content_type,
        **({"method": method} if method else {}),
    )
    if status in (200, 201) and found.get("id"):
        return _draft(found)
    if status == 404:
        raise Problem("not_found", "Gmail no longer has this draft", 404)
    if status in (401, 403):
        raise Problem(
            "gmail_refused", "Gmail refused this change; check the Whole Workspace connection and Gmail access", 403
        )
    if status in (400, 413):
        raise Problem("gmail_size", "Gmail refused this draft (HTTP " + str(status) + "); it may be too large", 413)
    raise Problem("gmail_unavailable", "Gmail did not answer; try again", 502, retryable=True)


def draft_update(c, mailbox, draft_id, raw, thread_id=""):
    """Replace a draft's message with this MIME (base64url), keeping the draft's id: {id, message, thread}. Gmail
    gives the new message its own id."""
    if _use_mcp_send():
        try:
            args = _parse_mime_for_mcp(raw, mailbox=mailbox)
            args["draftId"] = draft_id
            token = _token(c, mailbox, write=True)
            result = google_mcp.gmail("update_draft", args, token=token, identity=mailbox)
            if isinstance(result, dict) and result.get("id"):
                return _draft(google_mcp.mcp_draft_to_rest(result))
            raise google_mcp.McpFallback()
        except google_mcp.McpFallback:
            pass
    token = _token(c, mailbox, write=True)
    path = "drafts/" + urllib.parse.quote(draft_id, safe="")
    thread = {"threadId": thread_id} if thread_id else {}
    if len(raw) <= INLINE_RAW_MAX:
        return _draft(
            _call(mailbox, path, token, data={"id": draft_id, "message": {"raw": raw, **thread}}, method="PUT")
        )
    url = UPLOAD + urllib.parse.quote(mailbox, safe="") + "/" + path
    return _draft_upload(url, token, raw, {"id": draft_id, "message": thread}, method="PUT")


def draft_create(c, mailbox, raw, thread_id=""):
    """A new Gmail draft of this MIME (base64url), in `thread_id` when it answers one: {id, message, thread}. A draft
    over INLINE_RAW_MAX (an email with files) goes up as a multipart upload, as a large send does."""
    if _use_mcp_send() and not thread_id:
        try:
            args = _parse_mime_for_mcp(raw, mailbox=mailbox)
            token = _token(c, mailbox, write=True)
            result = google_mcp.gmail("create_draft", args, token=token, identity=mailbox)
            if isinstance(result, dict) and result.get("id"):
                return _draft(google_mcp.mcp_draft_to_rest(result))
            raise google_mcp.McpFallback()
        except google_mcp.McpFallback:
            pass
    token = _token(c, mailbox, write=True)
    if len(raw) <= INLINE_RAW_MAX:
        message = {"raw": raw, **({"threadId": thread_id} if thread_id else {})}
        return _draft(_call(mailbox, "drafts", token, data={"message": message}))
    meta = {"message": {"threadId": thread_id}} if thread_id else {}
    return _draft_upload(UPLOAD + urllib.parse.quote(mailbox, safe="") + "/drafts", token, raw, meta)


# A draft's format=raw answer: the whole email base64url-encoded, up to the send gate's limit, with room for the JSON.
DRAFT_RAW_MAX_BYTES = MAX_RAW * 4 // 3 + 1024 * 1024


def draft_raw(c, mailbox, draft_id):
    """A draft's MIME (base64url), thread and message id, as Gmail holds it now: what a send of the draft freezes."""
    if _use_mcp():
        try:
            token = _token(c, mailbox)
            result = google_mcp.gmail(
                "get_draft", {"draftId": draft_id, "messageFormat": "RAW"}, token=token, identity=mailbox
            )
            if isinstance(result, dict):
                raw_data = result.get("raw")
                if isinstance(raw_data, str) and raw_data:
                    return {
                        "raw": raw_data.rstrip("="),
                        "thread": str(result.get("threadId") or ""),
                        "message": str(result.get("messageId") or ""),
                    }
            raise google_mcp.McpFallback()
        except google_mcp.McpFallback:
            pass
    found = _call(
        mailbox,
        "drafts/" + urllib.parse.quote(draft_id, safe=""),
        _token(c, mailbox),
        max_bytes=DRAFT_RAW_MAX_BYTES,
        format="raw",
    )
    message = found.get("message") if isinstance(found, dict) else None
    if not isinstance(message, dict) or not isinstance(message.get("raw"), str) or not message["raw"]:
        raise Problem("gmail_unavailable", "Gmail returned an incomplete draft; try again", 502, retryable=True)
    return {
        "raw": message["raw"].rstrip("="),
        "thread": str(message.get("threadId") or ""),
        "message": str(message.get("id") or ""),
    }


def draft_delete(c, mailbox, draft_id):
    """Discard one draft. True when Gmail deleted it, False when it was already gone (or the id is no draft id)."""
    url = BASE + urllib.parse.quote(mailbox, safe="") + "/drafts/" + urllib.parse.quote(draft_id, safe="")
    status = gmail_delete_call(url, token=_token(c, mailbox, write=True))
    if status in (200, 204):
        return True
    if status in (400, 404):
        return False
    if status in (401, 403):
        raise Problem("gmail_refused", "Gmail refused this change; check the connection and Gmail access", 403)
    raise Problem("gmail_unavailable", "Gmail did not answer; try again", 502, retryable=True)
