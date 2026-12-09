"""Incremental multipart parsing: bounded fields and private, short-lived disk spools."""

import asyncio
import hashlib
import tempfile
from contextlib import ExitStack

from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header

from .store import Problem

FORM_FIELDS_MAX_BYTES = 2_000_000


async def parser_work(fn, *args):
    # A canceled request must not close spools while a worker is still writing.
    worker = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await worker
        raise


async def parse(request, limit, directory, allowed=("name", "note", "ask"), *, max_files=None):
    """The form's text fields (only `allowed`) and its file parts (`file`, an optional `poster`), each file spooled to a
    private temporary file as it arrives and hashed. With max_files, accept ordered, repeated files/files[] parts
    instead and leave text field validation to the caller. The caller closes the returned stack."""
    _, options = parse_options_header(request.headers.get("content-type", ""))
    boundary = options.get(b"boundary")
    if not boundary or len(boundary) > 200:
        raise Problem("validation", "Multipart upload needs a valid boundary", 422)
    try:
        await asyncio.to_thread(directory.mkdir, parents=True, mode=0o700, exist_ok=True)
    except OSError:
        raise Problem(
            "blob_storage", "Upload staging is unavailable; check disk space and permissions", 503, True
        ) from None
    stack = ExitStack()
    fields, files, part, headers = {}, {}, {}, {}
    finished = False
    field_bytes = 0

    def fail(detail):
        raise Problem("validation", detail, 422)

    def begin():
        part.clear()
        headers.clear()
        part.update(
            header_name=bytearray(), header_value=bytearray(), data=bytearray(), size=0, header_count=0, header_bytes=0
        )

    def header_bytes(size):
        part["header_bytes"] += size
        if part["header_bytes"] > 8192:
            fail("Upload part headers exceed 8 KB")

    def header_field(data, start, end):
        header_bytes(end - start)
        part["header_name"].extend(data[start:end])
        if len(part["header_name"]) > 1024:
            fail("Upload header is too long")

    def header_value(data, start, end):
        header_bytes(end - start)
        part["header_value"].extend(data[start:end])
        if len(part["header_value"]) > 4096:
            fail("Upload header is too long")

    def header_end():
        part["header_count"] += 1
        header_bytes(4)  # colon, space and CRLF
        if part["header_count"] > 16:
            fail("Upload part has more than 16 headers")
        headers[bytes(part["header_name"]).lower()] = bytes(part["header_value"])
        part["header_name"].clear()
        part["header_value"].clear()

    def headers_done():
        disposition, opts = parse_options_header(headers.get(b"content-disposition", b""))
        name = opts.get(b"name", b"").decode("utf-8")
        if disposition != b"form-data" or not name:
            fail("Upload part needs a form field name")
        part["name"] = name
        if name in fields or (max_files is None and name in files):
            fail("Duplicate upload field")
        if b"filename" in opts:
            if max_files is None:
                if name not in ("file", "poster"):
                    fail("Use the file and optional poster fields")
                part["key"] = name
                part["limit"] = limit if name == "file" else 10_000_000
            else:
                if name not in ("files", "files[]"):
                    fail("Use the files field for attachments")
                if len(files) >= max_files:
                    raise Problem("too_large", f"Use at most {max_files} files", 413)
                part["key"] = len(files)
                part["limit"] = limit
            part["stream"] = stack.enter_context(tempfile.TemporaryFile(dir=directory))
            part["sha"] = hashlib.sha256()
            part["filename"] = opts[b"filename"].decode("utf-8")
            default_mime = b"application/octet-stream" if max_files is None else b"text/plain"
            part["mime"] = headers.get(b"content-type", default_mime).decode("ascii")
        else:
            if max_files is None and name not in allowed:
                fail("Unknown upload field")
            if max_files is not None and (name in ("files", "files[]") or len(fields) >= 30):
                fail("Invalid or too many upload fields")
            part["limit"] = 64_000 if max_files is None else FORM_FIELDS_MAX_BYTES

    def data(data, start, end):
        nonlocal field_bytes
        chunk = memoryview(data)[start:end]
        part["size"] += len(chunk)
        maximum = part["limit"]
        if part["size"] > maximum:
            raise Problem("too_large", f"{part['name']} exceeds the upload limit of {maximum} bytes", 413)
        if "stream" in part:
            part["sha"].update(chunk)
            part["stream"].write(chunk)
        else:
            field_bytes += len(chunk)
            if max_files is not None and field_bytes > FORM_FIELDS_MAX_BYTES:
                raise Problem("too_large", "Upload text fields exceed 2 MB in total", 413)
            part["data"].extend(chunk)

    def end():
        if "stream" in part:
            if max_files is None and part["size"] == 0:
                fail("A file must contain at least one byte")
            part["stream"].seek(0)
            part["digest"] = part["sha"].hexdigest()
            files[part["key"]] = {k: part[k] for k in ("stream", "filename", "mime", "size", "digest")}
        else:
            fields[part["name"]] = part["data"].decode("utf-8")

    def complete():
        nonlocal finished
        finished = True

    parser = MultipartParser(
        boundary,
        {
            "on_part_begin": begin,
            "on_header_field": header_field,
            "on_header_value": header_value,
            "on_header_end": header_end,
            "on_headers_finished": headers_done,
            "on_part_data": data,
            "on_part_end": end,
            "on_end": complete,
        },
    )
    try:
        async for chunk in request.stream():
            await parser_work(parser.write, chunk)
        await parser_work(parser.finalize)
        if not finished:
            fail("Send a complete multipart upload")
        if max_files is None and "file" not in files:
            fail("Send a multipart upload with a file field")
        return fields, files, stack
    except BaseException as exc:
        stack.close()
        # Starlette's receive task group wraps the request guard's chunked-body refusal.
        failure = exc
        while isinstance(failure, BaseExceptionGroup) and len(failure.exceptions) == 1:
            failure = failure.exceptions[0]
        if failure is not exc and isinstance(failure, Problem):
            raise failure from None
        if isinstance(exc, OSError):
            raise Problem("blob_storage", "Upload staging failed; free disk space and retry", 503, True) from None
        # New parsers enforce their own header caps before our callbacks run.
        if isinstance(exc, MultipartParseError) and str(exc) in (
            "Maximum header size exceeded",
            "Maximum header count exceeded",
        ):
            raise Problem("validation", "Upload part headers exceed the parser limit", 422) from None
        if isinstance(exc, (ValueError, UnicodeError)):
            raise Problem("validation", "Malformed multipart upload", 422) from None
        raise
