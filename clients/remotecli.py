"""HTTP implementation of the `hub` commands (`clients/hubcli.py` parses them); never opens a database."""

import base64
import csv
import io
import json
import os
import re
import sys
import time
import uuid
from urllib.parse import quote
from pathlib import Path

if __package__ in (None, ""):  # imported by a script run from anywhere
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from clients import cli_spec, hubcli_pipelines
from clients.commands.calls import calendar_names, calendar_notes, calendar_text
from clients.renderers import contacts_text as contacts_text, growth_text as growth_text
from clients.tico import APIError, Client, tool_mark


def tool_name(fn):
    """The MCP tool a command runs: `message mark-read` is `tico_message_mark_read`."""
    return "tico_" + fn.replace(" ", "_").replace("-", "_")


def visuals_from_args(args):
    """`--visual` values with their `--title`s, in order: a file in the checkout, or ID@VERSION already in Tico."""
    paths, titles = list(getattr(args, "visual", None) or []), list(getattr(args, "visual_title", None) or [])
    if len(titles) > len(paths):
        raise APIError("validation", "Each --title goes with a --visual", 422)
    out = []
    for index, value in enumerate(paths):
        title = titles[index] if index < len(titles) else ""
        known = re.fullmatch(r"[^/@\s]+@[1-9][0-9]*", value) and not os.path.exists(value)
        out.append({"file" if known else "path": value, "title": title})
    return out


def message_files(args):
    """`tico message send`'s files in order: each `--visual` with its `--title`, then each `--attach` (a file in the
    checkout, shown as its kind allows: a page or picture inline, anything else a file chip)."""
    visuals = visuals_from_args(args) if getattr(args, "visual", None) else []
    return visuals + [{"path": path, "title": ""} for path in getattr(args, "attach", None) or []]


def _delivery(args):
    """The request's delivery fields from the command's --steer, --queue or --defer (clients/hubcli.py)."""
    from clients.hubcli import delivery_of

    return delivery_of(args)


def _contacts_args(args):
    """`tico contacts attribute add` flags as the tool takes them: each --option pair is a {key, label} option."""
    if getattr(args, "options", None) is not None:
        args.options = [{"key": key, "label": label} for key, label in args.options]
    return args


def unwrap(result):
    """A write's task as the CLI prints it: the task alone when the answer is only `{"task": ...}`."""
    return result["task"] if isinstance(result, dict) and set(result) == {"task"} else result


def via_tool(client, args, **more):
    """Run the tool of the command's own name with the command's flags as its arguments."""
    from clients import hubtools

    fields = {
        k: v
        for k, v in vars(args).items()
        if k not in ("cmd", "sub", "subsub", "fn", "visual", "visual_title", "as_text") and v is not None
    }
    if getattr(args, "visual", None):
        fields["visuals"] = visuals_from_args(args)
    fields["operation_id"] = fields.get("operation_id") or os.environ.get("HUB_OPERATION_ID")
    fields.update(more)
    name = tool_name(args.fn)
    with tool_mark(client, name, "cli"):
        return hubtools.BY_NAME[name]["fn"](client, fields)


def automation(client, args):
    """`tico automation create|update|inbox`: the flows read from a file or stdin. The other leaves are specs
    (clients/commands/automations.py)."""
    from clients import hubtools

    def flow(path):
        try:
            data = json.loads(sys.stdin.read() if path == "-" else Path(path).read_text())
        except ValueError as exc:
            raise APIError("file", f"--file is not JSON ({exc})") from None
        if not isinstance(data, dict):
            raise APIError("file", "--file must hold a JSON object")
        return data

    run = lambda name, fields: hubtools.BY_NAME[name]["fn"](
        client, {**fields, "operation_id": os.environ.get("HUB_OPERATION_ID")}
    )
    if args.sub == "inbox":
        return run("tico_inbox_send", {"inbox": args.inbox, **({"send": args.send == "on"} if args.send else {})})
    fields = {"id": args.id} if hasattr(args, "id") else {}
    if args.sub == "create":
        fields.update(flow(args.file))
    elif args.sub == "update":
        fields.update(flow(args.file) if args.file else {})
        fields.update({k: getattr(args, k) for k in ("name", "summary") if getattr(args, k) is not None})
        if args.enable or args.disable:
            fields["enabled"] = bool(args.enable)
    return run(tool_name(args.fn), fields)


def product_repo_create(client, name, *, confirm=None, stdin=None, stderr=None):
    """Preview the exact target and require the exact org/name before writing: typed at a terminal, or given as
    `confirm` (`--confirm`, for a bot's turn, which has no terminal) and checked against the preview."""
    stdin = stdin or sys.stdin
    stderr = stderr or sys.stderr
    request_id = os.environ.get("HUB_OPERATION_ID") or uuid.uuid4().hex
    key = request_id + ":product-repository"
    if len(key) > 200:
        raise APIError(
            "operation_id",
            "HUB_OPERATION_ID is too long for a product-repository idempotency key; no repository was created",
            422,
        )
    preview = client.get("github/product-repos/preview", name=name)
    print(f"Product repository preview: {preview['repository']} · private · empty (no initial commit)", file=stderr)
    print(f"GitHub App capability: {preview['capability']}. {preview['capability_detail']}", file=stderr)
    if preview["capability"] != "available":
        raise APIError("github_capability", preview["capability_detail"], 409)
    if confirm is not None:
        if confirm != preview["repository"]:
            raise APIError(
                "confirmation_required",
                f"--confirm must be the exact preview target {preview['repository']}; no repository was created",
                409,
            )
    elif not stdin.isatty():
        raise APIError(
            "confirmation_required",
            f"Confirm the exact target: run it again with --confirm {preview['repository']}, or type it at an interactive terminal; no repository was created",
        )
    else:
        print(f"Type {preview['repository']} to create it: ", end="", file=stderr, flush=True)
        if stdin.readline().strip() != preview["repository"]:
            raise APIError("canceled", "Confirmation did not match; no repository was created")
    return client.post(
        "github/product-repos",
        {
            "org": preview["org"],
            "name": preview["name"],
            "visibility": preview["visibility"],
            "auto_init": preview["auto_init"],
            "confirmed": True,
        },
        key=key,
    )


def counsel_held(args):
    """The Rules Owner runs a shell, so its CLI is held to the tools it is offered as its MCP is (hubtools.COUNSEL_TOOLS): a web
    search or fetch, a message, and every other command outside that list are refused before anything is sent."""
    from clients import hubtools

    if (os.environ.get("HUB_BOT") or os.environ.get("HUB_EMPLOYEE") or "").strip() != hubtools.RULES_OWNER_BOT:
        return
    fn = getattr(args, "fn", None)
    entry = hubtools.BY_NAME.get(tool_name(fn)) if fn else None
    if entry and hubtools.COUNSEL not in hubtools.offered_to(entry):
        raise SystemExit(f"{fn} is not available to the Rules Owner: it has no credentials and sends nothing")


# The aliases hubcli.parser() declares. Argparse keeps the spelling typed (`tico tasks list` sets cmd to "tasks"), and the
# dispatch below tests the canonical names, so each alias is renamed once, here, before anything is dispatched on it.
COMMAND_ALIASES = {
    "tasks": "task",
    "automations": "automation",
    "bots": "bot",
}


def canonical_names(args):
    """Rename an aliased command on a parsed line to the name it stands for. `fn` is already the canonical name, set by
    each leaf of the parser."""
    args.cmd = COMMAND_ALIASES.get(args.cmd, args.cmd)
    return args


# The Calendar commands that read events, times or bookings (tico_calendar_*). `list` is one of them only with a Calendar
# flag: without one it is the company calendar's appointments, as it has always been, and `schedule` and `status` are too.
CALENDAR_SUBS = ("list", "free", "add", "move", "cancel", "search")
CALENDAR_EVENT_FLAGS = ("who", "from_", "to", "kinds", "json")


def calendar_on_events(args):
    return args.sub != "list" or any(getattr(args, flag, None) for flag in CALENDAR_EVENT_FLAGS)


def calendar_text_mode(args):
    """Whether a Calendar command prints lines a person reads; --json asks for the response as it came."""
    return (
        args.cmd == "calendar"
        and args.sub in CALENDAR_SUBS
        and calendar_on_events(args)
        and not getattr(args, "json", False)
    )


def calendar_command(client, args):
    """`tico calendar list` with a Calendar flag: the events on calendars (tico_calendar_events). The other Calendar
    leaves are specs (CALENDAR in clients/commands/calls.py)."""
    from clients import hubtools

    fields = {
        "who": calendar_names(args.who, text=True) or args.calendar or None,
        "from": args.from_,
        "to": args.to,
        "kinds": args.kinds,
        "operation_id": os.environ.get("HUB_OPERATION_ID"),
    }
    return hubtools.BY_NAME["tico_calendar_events"]["fn"](client, fields)


def run(args, who=None):
    if who:
        raise APIError("identity", "Remote identity comes from authentication; --human is unavailable")
    canonical_names(args)
    counsel_held(args)
    # A query may run for 20 s on the server before it is stopped, a decision's providers 25 s; leave room for that.
    # A browser verb waits up to 30 s for the computer that runs Chrome; a retry could click twice, so there is none.
    browsing = args.cmd in ("browser", "login")
    client = Client(
        os.environ["HUB_API_URL"],
        os.environ.get("HUB_TOKEN", ""),
        timeout=40
        if browsing
        else 45
        if args.cmd in ("decision", "gateway")
        else 30
        if args.cmd == "sql"
        else 120
        if args.cmd == "listening" or args.fn == "market import"
        else 130
        if args.cmd == "inbound"
        else 15,
        **({"retries": 0} if browsing else {}),
    )
    fn = args.fn
    if args.cmd == "calendar" and args.sub == "list" and calendar_on_events(args):
        return calendar_command(client, args)
    if (spec := cli_spec.of(args)) is not None:  # a command declared as a spec (clients/cli_spec.py)
        return spec.call(client, args)
    if fn in hubcli_pipelines.COMMANDS:  # `tico task request` and the other pipeline leaves
        return via_tool(client, args)

    from clients.commands import connections as hubtools_connections

    if fn in hubtools_connections.COMMANDS:
        return hubtools_connections.run_command(client, args)
    if args.cmd == "alerts":
        return via_tool(client, args)
    if args.cmd == "contacts":
        return via_tool(client, _contacts_args(args))
    if fn in ("token list", "token create", "token revoke"):  # clients/cli_plumbing.py
        return via_tool(client, args)
    if args.cmd == "call":
        return via_tool(client, args)
    if fn == "team icon":
        with Path(args.file).open("rb") as source:
            return client.post_bytes("team/icon", source)
    if fn in ("task worktree add", "task worktree attach", "task worktree setup"):
        from clients.commands.task_work import worktree

        return worktree(args.worktree_sub, getattr(args, 'repo', None) or getattr(args, 'path', None), args.task)
    if args.cmd == "repo":
        from clients import hubtools

        if args.fn == "repo review":
            body = Path(args.body_file).read_text() if args.body_file else args.body
            return hubtools.repo_review(
                client,
                {
                    "repository": args.repository,
                    "number": args.number,
                    "head": args.head,
                    "verdict": args.verdict,
                    "body": body,
                    **({"operation_id": args.operation_id} if args.operation_id else {}),
                },
            )
        return product_repo_create(client, args.name, confirm=args.confirm)
    if fn in ("bot copy", "skill copy", "skill submit"):
        return via_tool(client, args)  # they work in this computer's workspace (clients/botcopy.py)
    if fn == "skill list":
        return via_tool(client, args)
    if fn == "bot app-shot":
        return via_tool(client, args)  # it writes the PNG on this computer
    if args.cmd in ("template", "bot"):  # `bot create`, `check` and `model`; the other bot leaves are specs
        return bots(client, args)
    if fn in (
        "update create",
        "origin show",
        "brief",
        "mcp stats",
        "calendar list",
        "run list",
        "message list",
        "message mark-read",
        "setup show",
        "setup complete",
    ):
        return via_tool(client, args)
    if fn == "run export":
        from clients import hubtools

        if not args.fixture:
            return hubtools.BY_NAME["tico_run_export"]["fn"](client, {"run": args.run})
        found = hubtools.run_export_full(client, args.run)
        return {"written": hubtools.write_fixture(found, Path(args.out or "."))}
    if fn == "roadmap tasks":
        return via_tool(client, args)
    if args.cmd == "chat":
        return via_tool(client, args)
    if fn == "audit":
        return via_tool(client, args)
    if args.cmd in ("api", "credential") or fn == "message redact":
        return agent_ops_tools(client, args)
    if args.cmd == "classify":
        from clients import hubtools

        text = Path(args.file).read_text(errors="replace") if args.file else sys.stdin.read()
        return hubtools.BY_NAME["tico_classify"]["fn"](client, {"text": text})
    if fn in ("decision readout", "decision outcome"):
        return via_tool(client, args)
    if args.cmd == "decision":
        return judge(client, args)
    if fn == "meeting import":  # the other meeting leaves are specs (clients/commands/calls.py)
        from clients import hubtools

        fields = {k: v for k, v in vars(args).items() if k not in ("cmd", "sub", "fn") and v is not None}
        return hubtools.meetings_import_file(client, fields)
    if args.cmd == "grokbot":
        from clients import hubtools

        body = json.loads(Path(args.file).read_text())
        return hubtools.BY_NAME["tico_grokbot_sync"]["fn"](client, body)
    if args.cmd == "external":
        from clients import hubtools

        body = json.loads(Path(args.file).read_text())
        return hubtools.BY_NAME["tico_external_sync"]["fn"](client, {**body, "provider": args.provider})
    if args.cmd == "db":
        # Runs here, beside the credential; the hub only checks who is asking and keeps the audit.
        from clients import dbquery

        return dbquery.run(client, args)
    if args.cmd == "service-key":
        # A person's own shell (hubtools.SHELL_ONLY): a new key is shown to them, never to an agent's context.
        if fn == "service-key create":
            return client.post(
                "service-keys",
                {"label": args.label, "scope": getattr(args, "scope", "tasks")},
                key=os.environ.get("HUB_OPERATION_ID"),
            )
        if fn == "service-key revoke":
            return client.post("service-keys/" + args.id + "/revoke", {}, key=os.environ.get("HUB_OPERATION_ID"))
        return client.get("service-keys")["keys"]
    if args.cmd == "ok":
        return unwrap(via_tool(client, args))
    identity = []  # GET /me, read the first time a command needs the caller: most of these never do

    def me():
        if not identity:
            identity.append(client.get("me"))
        return identity[0]

    key = os.environ.get("HUB_OPERATION_ID")

    def post(path, body, suffix="", delegate=False):
        # `delegate`: the person's message the Assistant cites for a task action they asked for (`--on-behalf-of`).
        result = (
            client.call("POST", path, body, (key + suffix) if key else None, delegate=delegate)
            if delegate
            else client.post(path, body, key=(key + suffix) if key else None)
        )
        return result["task"] if isinstance(result, dict) and set(result) == {"task"} else result

    def target(value):
        return me()["actor"] if value in ("me", "self") else value

    cmd, sub = args.cmd, getattr(args, "sub", None)
    if cmd == "whoami":
        from clients import cli_plumbing

        return cli_plumbing.identity(client, me())  # plus the company, its address and the profile in use
    if fn == "message send":
        from clients import hubtools

        return hubtools.BY_NAME["tico_message_send"]["fn"](
            client,
            {
                "to": args.to,
                "text": args.text,
                "fyi": args.fyi,
                "dry_run": args.dry_run,
                "conversation_id": args.conversation,
                "refs": args.ref or [],
                **({"shows": args.show} if getattr(args, "show", None) else {}),
                "command": getattr(args, "command", False),
                "steer": getattr(args, "steer", False),
                "needs_action": getattr(args, "needs_action", False),
                **({"wait_s": args.wait_s} if getattr(args, "wait_s", 0) else {}),
                "operation_id": key,
                **_delivery(args),
                **({"visuals": attached} if (attached := message_files(args)) else {}),
            },
        )

    def call_tool(name, fields):
        """The tool a command runs, with the request's operation id (a retry lands once)."""
        from clients import hubtools

        return hubtools.BY_NAME[name]["fn"](client, {**fields, "operation_id": key} if key else fields)

    if fn == "note create":
        text = Path(args.text_file).read_text() if args.text_file else args.text
        return call_tool(
            "tico_note_create",
            {"to": target(args.to), "text": text, "defer_for": getattr(args, "defer_for", None)},
        )
    if fn == "note list":
        since = args.since
        m = re.fullmatch(r"(\d+)([hd])", since or "")
        if m:
            hours = int(m.group(1)) * (24 if m.group(2) == "d" else 1)
            since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours * 3600))
        return client.get(
            "notes",
            to=target(args.to) if args.to else None,
            sender=target(args.sender) if args.sender else None,
            since=since,
            waiting="true" if args.waiting else None,
            limit=args.limit,
        )
    if fn == "note delete":
        return call_tool("tico_note_delete", {"id": args.id})
    if cmd == "task":
        asked = getattr(args, "on_behalf_of", None) or False
        if sub == "create":
            from clients import hubtools

            fields = {
                "owner": args.owner,
                "title": args.title,
                "message": Path(args.message_file).read_text() if args.message_file else args.message,
                "due": args.due,
                "goal_id": getattr(args, "goal", None) or None,
                "labels": [x.strip() for one in args.label or [] for x in one.split(",") if x.strip()] or None,
                "links": list(args.link) if args.link else None,
                "readers": list(args.readers) if getattr(args, "readers", None) else None,
                "shared_with": list(args.shared_with) if getattr(args, "shared_with", None) else None,
                "operation_id": key,
            }
            for field in (
                "parent",
                "pipeline",
                "private",
                "follow",
                "top",
                "request_id",
                "number",
                "model",
                "effort",
                "harness",
                "visibility",
                "public_title",
                "public_summary",
                "for_actor",
                "from_message",
                "after",
                "primary_link",
                "primary_status",
                "entity",
                "route",
            ):
                fields[field] = getattr(args, field, None)
            return unwrap(hubtools.task_create(client, {k: v for k, v in fields.items() if v is not None}))
        if sub == "ask":
            # The engine's commands (docs/dev/pipelines-v3.md S16): each sends the version the bot passed, never one read now.
            return unwrap(via_tool(client, args))
        if sub == "give":  # `--to <person>`, or the person as a third word
            args.to = args.to or args.to_person
            del args.to_person
            return unwrap(via_tool(client, args))
        if sub == "comment":
            from clients.task_review import attachment

            references = list(getattr(args, "file", None) or [])
            if args.dry_run and (references or args.attach or args.visual):
                raise ValueError("Check the comment without attachments in a dry run")
            for index, path in enumerate(getattr(args, "attach", None) or []):
                made = post(f"tasks/{args.id}/files", attachment(path), suffix=f":attachment:{index}")
                references.append(f"{made['file_id']}@{made['version']}")
            fields = {"id": args.id, "text": args.text, "dry_run": args.dry_run, **_delivery(args)}
            if references:
                fields["attachments"] = references
            if getattr(args, "visual", None):
                fields["visuals"] = visuals_from_args(args)
            if getattr(args, "needs_action", False):
                fields["needs_action"] = True
            if getattr(args, "public", None):
                fields["public"] = True
            if getattr(args, "ok", None):
                fields["ok"] = args.ok
            for field in ("reply_to", "to"):  # a Reply, a session message (POST .../comments)
                if getattr(args, field, None) is not None:  # an empty one is refused by the tool, never dropped
                    fields[field] = getattr(args, field)
            if asked:
                fields["on_behalf_of"] = asked
            return call_tool("tico_task_comment", fields)  # a CommentResult, never a bare task
        if sub in ("relate", "unrelate"):
            return via_tool(client, args)  # the tool says what to do instead of blocks and blocked_by
        if sub == "attach":
            if getattr(args, "replaces", None) is not None and (
                getattr(args, "doc", None) or getattr(args, "req", None)
            ):
                from clients.commands.task_work import REPLACES_ALONE

                raise APIError("validation", REPLACES_ALONE, 422)
            if getattr(args, "doc", None):  # a document is a page: the request `tico page publish --task --as` sends
                from clients import hubtools
                from clients.commands._shared import DOCUMENT_NOTE, document_attachment

                if getattr(args, "note", None) is not None:
                    raise APIError("validation", DOCUMENT_NOTE, 422)
                fields = {"path": args.file, "task": args.id, "as": args.doc}
                fields["operation_id"] = os.environ.get("HUB_OPERATION_ID")
                return document_attachment(hubtools.pages_publish_path(client, fields), args.doc)
            if getattr(args, "req", None):
                return via_tool(client, args, page=args.file)
            path = Path(args.file)
            body = {"name": args.name or path.name}
            for field in ("note", "replaces"):
                if getattr(args, field, None) is not None:
                    body[field] = getattr(args, field)
            if client.features().get("task_files_multipart"):
                uploads = {"file": path}
                if getattr(args, "poster", None):
                    uploads["poster"] = Path(args.poster)
                return client.post_multipart(f"tasks/{args.id}/files", uploads, body, key=key)
            if path.stat().st_size > 10_000_000:
                raise APIError(
                    "too_large", "This server accepts files up to 10 MB; upgrade it for streaming uploads", 413
                )
            with path.open("rb") as source:
                data = source.read(10_000_001)
            if len(data) > 10_000_000:
                raise APIError("too_large", "This server accepts files up to 10 MB", 413)
            try:
                body["text"] = data.decode("utf-8")
            except UnicodeDecodeError:
                body["content_base64"] = base64.b64encode(data).decode("ascii")
            return post(f"tasks/{args.id}/files", body)
    if fn == "listening save":  # `listening sources` is a spec (clients/commands/listening.py)
        text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text()
        try:
            read = json.loads(text)
        except ValueError as exc:
            raise APIError("file", f"--file is not JSON ({exc})") from None
        if not isinstance(read, dict):
            raise APIError("file", "--file must hold a JSON object")
        return post("listening/sources/" + quote(args.source, safe="") + "/items", read)
    if fn == "conversation show":
        return call_tool(
            "tico_conversation_show", {"conversation": args.conversation, "before": args.before, "since": args.since}
        )
    if cmd == "automation":
        return automation(client, args)
    if cmd == "calendar":
        from clients import hubtools

        description = Path(args.description_file).read_text() if args.description_file else args.description
        return hubtools.BY_NAME["tico_calendar_schedule"]["fn"](
            client,
            {
                "calendar": args.calendar,
                "title": args.title,
                "start": args.start,
                "end": args.end,
                "attendees": args.attendee,
                "description": description,
                "add_meet": not args.no_meet,
                "operation_id": key,
            },
        )
    if cmd == "sql":
        return unwrap(
            call_tool("tico_sql", {"sql": args.sql, "params": sql_params(args.param), "max_rows": args.max_rows})
        )
    raise APIError("unsupported", "This command is not supported by the remote API")


def agent_ops_tools(client, args):
    """`tico api`, `tico credential ...`, `tico message redact`: the tool of the same name. A secret is read from standard input, never from the command line."""
    from clients import hubtools

    key = os.environ.get("HUB_OPERATION_ID")
    if args.fn == "api":
        source = getattr(args, "file", None)
        if source and args.body:
            raise APIError("body", "Give the body one way: inline, or --file PATH")
        if "-" in (args.body, source):
            text = sys.stdin.read()
        elif source:
            try:
                text = Path(source).expanduser().read_text()
            except OSError as exc:
                raise APIError("body", f"Cannot read {source}: {exc.strerror}") from None
        else:
            text = args.body
        try:
            body = json.loads(text) if text else None
        except ValueError:
            raise APIError("body", "The body must be JSON") from None
        return hubtools.BY_NAME["tico_api"]["fn"](
            client,
            {
                "method": args.method,
                "path": args.path,
                "body": body,
                "operation_id": key,
                **({"on_behalf_of": args.on_behalf_of} if getattr(args, "on_behalf_of", None) else {}),
            },
        )
    name = tool_name(args.fn)
    fields = {
        k: v
        for k, v in vars(args).items()
        if k not in ("cmd", "sub", "subsub", "fn", "what", "no_redact") and v is not None
    }
    if args.fn in ("credential set", "message redact"):
        value = sys.stdin.read().rstrip("\n")
        if not value:
            raise APIError("value", "Give the secret on standard input: printf '%s' \"$VALUE\" | hub " + args.fn)
        fields["value"] = value
        if args.fn == "credential set" and getattr(args, "no_redact", False):
            fields["redact"] = False
    fields["operation_id"] = key
    return hubtools.BY_NAME[name]["fn"](client, fields)


# ----------------------------------------------------------------------------- bots
def bots(client, args):
    """`tico template list`, `tico bot create|check` and `tico bot model`: how Agent Ops sets the chosen bots up. The other
    `tico bot` commands are specs (BOT in clients/commands/bots.py).

    The materialization is `clients/catalog.py`, which needs no network. What comes from the
    server is this company's names, the onboarding answers everybody's `knowledge/company.md` is
    written from, and the instructions the person wrote for this particular bot.
    """
    from clients import catalog

    workspace = Path(os.environ.get("HUB_WORKSPACE") or "")
    if args.fn == "template list":
        try:
            # The server's cards carry the instructions onboarding filled in; a server without
            # the endpoint still lets a bot read this checkout's own templates.
            return client.get("templates")["cards"]
        except (APIError, KeyError, TypeError):
            return catalog.cards()
    if args.fn == "bot model" or (args.fn == "bot create" and args.record_only):
        from clients import hubtools

        fields = {
            k: v
            for k, v in vars(args).items()
            if k not in ("cmd", "sub", "subsub", "fn", "record_only") and v not in (None, [])
        }
        if args.fn == "bot create" and args.record_only:
            fields["build"] = False
        fields["operation_id"] = os.environ.get("HUB_OPERATION_ID")
        return hubtools.BY_NAME[tool_name(args.fn)]["fn"](client, fields)
    if args.fn == "bot check":
        from clients.manifest import folder_dir

        try:
            found = client.get(f"bots/{args.slug}")
        except (APIError, AttributeError):
            found = None
        found = found if isinstance(found, dict) else {}
        # The server's record of this bot: its id and slug, either of which its checkout's manifest may name.
        also = [str(found[key]) for key in ("id", "slug") if found.get(key)]
        path = folder_dir(workspace, found.get("folder"), args.slug)  # the folder the server recorded, as before
        problems = catalog.check(path, args.slug, also)
        return {"ready": not problems, "problems": problems}
    if not args.template:
        raise APIError("usage", "tico bot create --template T builds the bot; --record-only only registers it")
    record = onboarding(client)
    chosen = (record.get("selected") or {}).get(args.slug) or {} if args.slug else {}
    registered = register_for_requester(client, args, chosen)
    slug = (registered or {}).get("slug") or args.slug or local_slug(client, args, workspace)  # the server's word wins
    path = catalog.materialize(
        args.template,
        slug,
        workspace,
        client.get("config"),
        record.get("answers") or {},
        display_name=args.name or chosen.get("display_name"),
        instructions=chosen.get("instructions"),
        folder=(registered or {}).get("folder"),
    )
    result = {
        "path": str(path),
        "template": args.template,
        "slug": slug,
        "committed": catalog.committed(path),
        "automations": seed_automations(
            client if registered is None else _person(client), slug, path, (registered or {}).get("id")
        ),
        **({"registered": registered} if registered else {}),
    }
    result["github"] = github_repository(client, slug, path)
    return result


def local_slug(client, args, workspace):
    """The slug for a bot built in a turn no person started, where the server did not pick one: from its name, else
    the template's, skipping the server's bots and any repository already in the workspace."""
    from clients import catalog
    from clients.manifest import OLD_REPO_PREFIX, REPO_PREFIX

    card = catalog.card(args.template) or {}
    try:
        known = {b.get("slug") or b.get("name") for b in client.get("bots", include_archived="1", fields="slug,name")}
    except (APIError, AttributeError, TypeError):
        known = set()
    reserved = ("assistant", "botops", "agent-ops", "librarian", "strategy-owner", "general-manager", "finance-owner")
    return catalog.free_slug(
        args.name or card.get("name") or args.template,
        lambda slug: (
            slug in known
            or slug in reserved
            or any((workspace / (prefix + slug)).exists() for prefix in (REPO_PREFIX, OLD_REPO_PREFIX))
        ),
    )


def github_repository(client, slug, path):
    """Give the new bot its empty private `<org>/bot-<slug>` on GitHub. The server records this computer as the one
    holding the build, so the bot's first placement is here, and this computer's runner publishes the history into it. No GitHub connected (or a rehearsal) leaves the bot on its computer, as before. When the GitHub App may not
    create repositories, the build is not finished: the command fails (non-zero) and says a person must act. The
    server has put one Needs-you task in front of the owner and finishes the repository on its own once they do; the
    bot stays planned with its files here. When the App is installed on chosen repositories only, or the name is
    already taken on GitHub by a repository this company did not make, no repository is made or adopted: the bot
    works from this computer and its history is not backed up to GitHub; nobody needs to act."""
    try:
        return client.post("github/repos", {"slug": slug, "empty": True})
    except APIError as exc:
        if exc.code in ("github_not_connected", "rehearsal"):
            return {"skipped": exc.detail}
        if exc.code in ("forbidden", "not_found"):
            # A bot the server has not registered stays on this computer, as before.
            return {"skipped": exc.detail, "note": f"register the bot, then tico bot repo-create {slug} --empty"}
        if exc.code in ("github_selected_repos", "github_repo_taken", "github_repo_exists"):
            return {"skipped": exc.detail}  # never adopt a repository this company may not have made
        if exc.code == "github_permission_missing":
            raise APIError(
                exc.code,
                f"Not finished: {exc.detail} The bot stays planned and its files are in {path}; "
                "finish and commit them there as usual.",
                exc.status,
                False,
                exc.operation_id,
            ) from None
        raise


def register_for_requester(client, args, chosen):
    """`tico bot create` in a turn a person's chat message started also registers the bot with the server as
    them (planned, they own it), so `tico bot update` and its routines have a bot to act on. A refusal for what that
    person may not do (no create_bots, the limit) stops the build; a turn no person started (onboarding, a
    routine) registers nothing here, as before."""
    try:
        return client.post(
            "bots/register",
            {
                **({"slug": args.slug} if args.slug else {}),
                "template": args.template,
                "on_behalf_of": "turn",
                "display_name": args.name or chosen.get("display_name") or "",
            },
        )
    except APIError as exc:
        if exc.code == "on_behalf_of":
            return None
        raise


def _person(client):
    from clients import hubtools

    return hubtools._as_person(client)


def seed_automations(client, slug, path, bot_id=None):
    """The template's `routines:` (older: `schedules:`) become the new bot's first automations: each a schedule (or an
    event, or a webhook trigger) and one bot turn with the routine's text. The manifest is read once, here, with its
    playbooks already rendered; from now on they are edited in Automations. The actor is `bot:<id>` (a bot's id is
    its primary key; its slug is only a label), looked up by slug when the registration did not return it."""
    from clients.manifest import manifest_path, routines_of
    from clients.routines import validate_schedules
    import yaml

    try:
        declared = routines_of(yaml.safe_load(manifest_path(path).read_text()) or {})
        entries = validate_schedules(declared, lambda rel: (path / rel).read_text())
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        return {"error": f"bot.yaml routines: {exc}"}
    if not entries:
        return []
    try:
        actor = "bot:" + (bot_id or client.get("bots/" + slug)["id"])
    except (APIError, KeyError, TypeError) as exc:
        return {"error": f"the bot's id for its routines: {exc}"}
    seeded = []
    for entry in entries:
        on = entry["on"] or ""
        trigger = (
            {"type": "webhook", "id": on[len("webhook.") :]}
            if on.startswith("webhook.")
            else {"type": "event", "name": on}
            if on
            else {"type": "schedule", "cron": entry["cron"], "tz": entry["timezone"]}
        )
        made = client.post(
            "automations",
            {
                "name": entry["title"][:120],
                "owner": actor,
                "enabled": entry["enabled"],
                "trigger": trigger,
                "steps": [
                    {
                        "id": "turn",
                        "type": "bot_turn",
                        "bot": actor,
                        "prompt": entry["instructions"] or "Do this routine's work.",
                    }
                ],
            },
        )
        seeded.append(made.get("id") or (made.get("automation") or {}).get("id"))
    return seeded


def onboarding(client):
    """What the person answered while picking their bots; {} on a server that has no onboarding."""
    try:
        record = client.get("setup")
    except APIError as exc:
        if exc.status in (403, 404):
            return {}
        raise
    return record if isinstance(record, dict) else {}


# ----------------------------------------------------------------------------- decisions
def judge(client, args):
    """`tico decision ask`: load the questions on this side, send them inline, print the answers.

    The hub knows nothing about question sets (questions/README.md): the set is read from this
    checkout, a dynamic choice is completed from `--option`, and the label is the set's
    `id@version` unless one is given."""
    from clients import judge as J

    if args.list:
        return J.list_sets()
    if bool(args.question_set) == bool(args.questions_file):
        raise APIError("usage", "tico decision ask takes --set <name> or --questions-file <file>, and --state-file")
    if not args.state_file:
        raise APIError("usage", "tico decision ask needs --state-file <json> (`-` for stdin)")
    try:
        if args.question_set:
            chosen = J.load_set(args.question_set)
            questions, label = dict(chosen["questions"]), chosen["label"]
        else:
            data = json.loads(Path(args.questions_file).read_text())
            questions = data.get("questions") if isinstance(data, dict) and "questions" in data else data
            label = data.get("label") if isinstance(data, dict) else None
        for spec in args.option or []:
            qid, _, path = spec.partition("=")
            if qid not in questions or not path:
                raise APIError("usage", f"--option names a question of the set and a file: {spec!r}")
            questions[qid] = J.with_options(questions[qid], json.loads(Path(path).read_text()))
        for qid, q in questions.items():
            if isinstance(q, dict) and q.get("dynamic"):
                raise APIError("usage", f"{qid} is a dynamic choice: complete it with --option {qid}=<file>")
        state = json.loads(sys.stdin.read() if args.state_file == "-" else Path(args.state_file).read_text())
    except J.JudgeError as exc:
        raise APIError(exc.code, exc.detail) from exc
    except OSError as exc:
        raise APIError("usage", f"cannot read {exc.filename}: {exc.strerror}") from exc
    except ValueError as exc:
        raise APIError("usage", f"not JSON: {exc}") from exc
    try:
        return J.through_hub(client)(state, questions, args.label or label)
    except J.JudgeError as exc:
        raise APIError(exc.code, exc.detail, exc.status, exc.retryable) from exc


def sql_params(pairs):
    """`--param key=value` pairs as the named bindings the API takes; numbers bind as numbers."""
    params = {}
    for pair in pairs or []:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise APIError("usage", "--param takes key=value")
        if re.fullmatch(r"-?\d+", value):
            params[key] = int(value)
        elif re.fullmatch(r"-?\d+\.\d+", value):
            params[key] = float(value)
        else:
            params[key] = value
    return params


def sql_table(result, width=60):
    """A compact aligned table, one value per cell, with a trailing count line."""
    columns, rows = result["columns"], result["rows"]
    cell = lambda value: ("" if value is None else " ".join(str(value).split()))[:width]
    grid = [[cell(v) for v in row] for row in rows]
    widths = [max([len(name)] + [len(row[i]) for row in grid]) for i, name in enumerate(columns)]
    lines = []
    if columns:
        lines.append("  ".join(name.ljust(widths[i]) for i, name in enumerate(columns)).rstrip())
        lines.append("  ".join("-" * w for w in widths))
        lines += ["  ".join(row[i].ljust(widths[i]) for i in range(len(columns))).rstrip() for row in grid]
    count = f"{result['row_count']} row{'s' if result['row_count'] != 1 else ''}"
    if result.get("truncated"):
        count += " shown (more available; add a LIMIT or raise --max-rows)"
    lines.append(f"{count} ({result['ms']} ms)" + (f"; {result['note']}" if result.get("note") else ""))
    return "\n".join(lines)


def sql_csv(result):
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(result["columns"])
    writer.writerows(result["rows"])
    return out.getvalue().rstrip("\n")


# `tico task worktree add` at the bot's worktree limit: Tico recorded a wait and wakes the task; end the turn.
WORKTREE_WAIT_EXIT = 3


def main(args, who=None, fields=None, after=None):
    """Run one parsed command and print its answer. `fields`: the global --fields (clients/profiles.py pick), which
    prints only those fields as JSON, in place of any text rendering. `after`: called with the answer once it is
    printed, when the command succeeded. Returns the exit code (clients/cli_plumbing.py)."""
    from clients import cli_plumbing, hubtools
    from clients.commands import connections as hubtools_connections

    try:
        result = run(args, who)
        if isinstance(result, dict) and result.get("private_readers"):
            # A private task's filer reads, first, who else reads it as it moves (backend/private_readers.py).
            print("tico: " + str(result["private_readers"]), file=sys.stderr)
        if fields:
            from clients import profiles

            print(json.dumps(profiles.pick(result, fields), indent=2, default=str))
        elif (spec := cli_spec.of(args)) is not None and spec.render and not args.json:
            print(spec.render(args, result))
        elif args.cmd == "sql" and not args.json:
            print(sql_csv(result) if args.csv else sql_table(result))
        elif args.cmd == "db" and not args.json:
            from clients import dbquery

            print(dbquery.render(result, args))
            return 0 if result.get("ok", True) else 2
        elif calendar_text_mode(args):
            print(calendar_text(args, result))
            for line in calendar_notes(result):
                print(line, file=sys.stderr)
        elif args.cmd == "contacts" and getattr(args, "as_text", False):
            print(contacts_text(args.fn, result))
        elif args.fn == "automation guide" and isinstance(result, dict) and "text" in result:
            print(result["text"])
        elif args.fn == "meeting read" and getattr(args, "notes", False):
            print(result["text"])
        elif (
            args.fn == "task show"
            and not getattr(args, "json", False)
            and isinstance(result, dict)
            and "text" in result
        ):
            print(result["text"])  # the lines a bot reads (docs/dev/pipelines-v3.md S16); --json prints the task
        elif args.fn == "bot go-live" and isinstance(result, dict) and result.get("state") == "waiting_for_repository":
            # Not an error and nothing to retry: Tico finishes it when the computer reports the repository.
            print(
                f"{args.bot} is placed on {result.get('computer')} and waiting for it to get the repository. "
                "Tico finishes going live (turns it on and starts its setup) when "
                f"{result.get('computer')} has the repository; nothing needs to run again."
            )
        else:
            print(json.dumps(result, indent=2))
        if args.fn == "file approved":
            return 0 if isinstance(result, dict) and result.get("approved") else 1
        if (code := hubtools_connections.exit_code(args.fn, result)) is not None:
            return code
        if isinstance(result, dict) and result.get("readback"):  # what a relation write stored, direction and all
            for line in result["readback"]:
                print("tico: stored: " + str(line), file=sys.stderr)
        if isinstance(result, dict) and result.get("warning"):  # saved, but a person should know why it waits
            print("tico: " + str(result["warning"]), file=sys.stderr)
        if isinstance(result, dict) and result.get("held"):  # a bot's message to a bot waits for its next run
            print("tico: " + str(result["held"]), file=sys.stderr)
        if after is not None:
            after(result)
        return 0
    except APIError as exc:
        if exc.code == "worktree_limit" and isinstance(exc.extra.get("wait"), dict):
            # Not a failure to retry: Tico holds this task's place and wakes it when the worktree is ready. The
            # status is its own so a script or harness can tell "end the turn" from an error.
            print(f"{exc.detail}")
            return WORKTREE_WAIT_EXIT
        if exc.code == "repository_waiting_for_permission":
            # Nothing to retry and nothing for the caller to build: the owner's Needs you task holds the fix.
            print(f"{exc.detail}.")
            return 2
        if calendar_text_mode(args):
            # The server's own words for the refusal (a rule that stops a booking names itself), as a line, not JSON.
            print(f"tico: {exc.detail or exc.code}", file=sys.stderr)
            return 1 if exc.retryable else 2
        if args.cmd == "task" and any(k in exc.extra for k in hubtools.REFUSAL_FIELDS):
            # A task refusal: the line, what is missing and the commands allowed next, so the bot acts instead of
            # retrying the same command.
            print(hubtools.refusal_text(hubtools.error_payload(exc), getattr(args, "id", None)))
            return 2
        if args.cmd in ("browser", "login") and not getattr(args, "json", False):
            print(exc.detail)  # one plain sentence and what to do next (clients/commands/browser.py SAYS)
            return cli_plumbing.exit_code(exc)
        print(
            json.dumps(
                {"error": exc.code, "detail": exc.detail, "retryable": exc.retryable, "operation_id": exc.operation_id},
                indent=2,
            )
        )
        return cli_plumbing.exit_code(exc)
    except ValueError as exc:
        if args.cmd != "task":
            raise
        # What the command needs first, in its own words ("Add --version N: ..."), as the MCP tool says it.
        print(json.dumps({"error": "usage", "detail": str(exc), "retryable": False}, indent=2))
        return cli_plumbing.EXIT_USAGE
