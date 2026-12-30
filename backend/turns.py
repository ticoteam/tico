"""What a bot's turn did, for the chat under its reply (#524).

A reply carries `refs.turn_id`, its attempt. `annotate` adds two things a person reading the room
may see: the titles of the tasks a message refers to, and `run` on a reply: the hub work the turn
did while it ran (tasks handed out, links filed, questions and messages sent, refusals) and the
size of its work (steps, tool calls, time). `GET /api/v2/turns/{id}/steps` is that work line by
line, read when someone opens it. Everything is read from what the hub already records; a row
the reader could not open on its own (a task or a conversation outside their reach) is left out.
"""

import json
import re
import sqlite3
from collections import OrderedDict
from contextlib import AbstractContextManager
from typing import Any, NamedTuple, cast

from fastapi import Request

from .store import H, Problem
from . import api_routing
from . import task_privacy as privacy
from . import bot_settings as BS
from . import read_cache, row_clock
from .deps import Injected

SAID_CHARS, THINKING_CHARS, STEP_LIMIT = 280, 2000, 300
# A tool event that opens a call; the next event for the same call closes it.
TOOL_START = {"started", "start", "running", "pending", "in_progress", "tool_execution_start"}
TOOL_QUIET = {"", "completed", "done", "success", "succeeded", "tool_execution_end"}
# Text deltas are the reply being typed and tokens/status are bookkeeping: none is a step. SQLite takes the partial index
# attempt_events_steps only for a query that repeats its WHERE term for term, so the two change together.
STEP_EVENTS = (
    "(kind='tool' OR kind='message' OR kind='error' OR (kind='delta' AND "
    "CASE WHEN json_valid(payload) THEN json_extract(payload,'$.delta_kind') END='thought'))"
)


# A tool event that reports a call's end (or its failure) is the same call the start already listed.
TOOL_ENDED = TOOL_QUIET | {"failed", "error", "cancelled", "canceled"}
TOOL_LABEL_CHARS = 60
# A call that moved to the background while it ran: still the same open call, so not a step of its own.
TOOL_BACKGROUNDED = "backgrounded"


def clip(text, limit):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def subagent_kind(p):
    """A subagent's type ("general-purpose") from a tool event that starts or ends one, else None. Only the type
    is read: its description and prompt are the call's arguments."""
    agent = p.get("subagent")
    if not isinstance(agent, dict):
        return None
    words = " ".join(re.sub(r"[^A-Za-z0-9_-]+", " ", str(agent.get("type") or "")).split())
    return words[:TOOL_LABEL_CHARS] or "agent"


def build_steps(rows):
    """One line per thing the turn did, from its attempt events: (kind, payload, created). A subagent is a
    `subagent` step; a call a subagent made is `nested`."""
    steps, calls, thinking = [], {}, None
    final = next(
        (str(p.get("text") or "") for kind, p, _ in reversed(rows) if kind == "message" and p.get("final")), ""
    )
    for kind, p, at in rows:
        if kind == "delta":  # the model's thinking arrives in pieces; one run of them is one step
            if not thinking and not str(p.get("text") or ""):
                continue  # an empty thought only says the model is thinking (Claude's runner), for the status line
            if not thinking:
                thinking = {"kind": "thinking", "tool": "", "text": "", "at": at}
                steps.append(thinking)
            thinking["text"] += str(p.get("text") or "")
            continue
        thinking = None
        if kind == "tool":
            name = str(p.get("tool") or p.get("name") or "tool")
            status = str(p.get("status") or p.get("state") or p.get("phase") or "").lower()
            key = p.get("item_id") or name
            agent = subagent_kind(p)
            if status == TOOL_BACKGROUNDED:
                if key in calls:
                    calls[key]["background"] = True
                continue
            if p.get("item_id") and key in calls and status in TOOL_START:
                # The same call again, once its input came (a runner reports a call as the model starts writing it).
                # Only an id says so: pi names its calls by tool alone, and two of one tool at once are two calls.
                if calls[key]["kind"] == "tool":
                    calls[key]["label"] = tool_label(p)
                if p.get("background"):
                    calls[key]["background"] = True
                continue
            if key in calls and status not in TOOL_START:
                step = calls.pop(key)
                outcome = "" if status in TOOL_QUIET else status
                step["text"] = f"{agent} · {outcome}" if agent and outcome else agent or outcome
                continue
            text = "" if status in TOOL_QUIET | TOOL_START else status
            if agent:
                step = {
                    "kind": "subagent",
                    "tool": "subagent",
                    "text": f"{agent} · {text}" if text else agent,
                    "at": at,
                }
            else:
                step = {"kind": "tool", "tool": name, "label": tool_label(p), "text": text, "at": at}
            if p.get("parent_id"):
                step["nested"] = True
            if p.get("background"):
                step["background"] = True
            steps.append(step)
            if status in TOOL_START:
                calls[key] = step
        elif kind == "message" and not p.get("final"):
            text = str(p.get("text") or "")
            if text.strip() and text.strip() != final.strip():
                steps.append({"kind": "said", "tool": "", "text": clip(text, SAID_CHARS), "at": at})
        elif kind == "error":
            steps.append(
                {"kind": "error", "tool": "", "text": clip(p.get("error") or p.get("text"), SAID_CHARS), "at": at}
            )
    for step in steps:
        if step["kind"] == "thinking":
            step["text"] = clip(step["text"], THINKING_CHARS)
    return steps[:STEP_LIMIT]


# A shell call's events name the program it runs (the runner's summary: `npm`, or `tico task close`), never its
# arguments. These tool names are shells.
SHELL_TOOLS = {"bash", "shell"}
# The words a shell line may start with before its work (`cd web && npm test`, `export X=1 && npm test`). The runner
# names the work past them; a summary stored by an older runner may still start with one.
SETUP_WORDS = {"cd", "source", ".", "export", "env"}
# The programs a shell call may be labelled with on its own. The runner sends a shell line's first program (or `hub` and
# its command path); a summary of any other shape, from a current or an older runner, is never shown.
SHELL_PROGRAMS = {
    "awk",
    "cargo",
    "cat",
    "cd",
    "curl",
    "docker",
    "find",
    "gh",
    "git",
    "go",
    "grep",
    "jq",
    "ls",
    "make",
    "node",
    "npm",
    "npx",
    "pnpm",
    "pytest",
    "python",
    "python3",
    "rg",
    "sed",
    "sqlite3",
    "wc",
    "yarn",
}
# A hub command's plain phrase, by its CLI words, every one a real command of clients/hubcli.py (or one of its top-level
# aliases, the RENAMED table). A word break is a space, so `read-back` is the two words `read back`. A phrase for a
# command's first word alone covers the rest of its group; the longest key that starts the command wins.
HUB_PHRASES = {
    "task create": "Filing a task",
    "task close": "Closing a task",
    "task done": "Finishing a task",
    "task move": "Moving a task",
    "task release": "Asking for a release",
    "task reassign": "Handing a task over",
    "task list": "Listing tasks",
    "task show": "Reading a task",
    "task update": "Updating a task",
    "task comment": "Commenting on a task",
    "task ask": "Asking a teammate",
    "task answer": "Answering an ask",
    "task file": "Filing a task",
    "task child": "Filing a task",
    "task": "Working on tasks",
    "message list": "Reading messages",
    "message send": "Sending a message",
    "conversation show": "Reading the chat",
    "history": "Reading the chat",
    "human list": "Reading people",
    "people": "Reading people",
    "bot show": "Checking bots",
    "bot status": "Checking bot status",
    "bot pause": "Pausing a bot",
    "bot resume": "Resuming a bot",
    "bot model": "Changing a bot's model",
    "bot owners": "Changing bot owners",
    "group": "Working on groups",
    "org": "Working on the org chart",
    "automation list": "Reading automations",
    "automation show": "Reading an automation",
    "automation create": "Creating an automation",
    "automation update": "Changing an automation",
    "rules": "Working on rules",
    "rule": "Working on rules",
    "goal show": "Reading a goal",
    "goal create": "Creating a goal",
    "goal list": "Reading goals",
    "goal company": "Reading goals",
    "goal": "Working on goals",
    "file list": "Reading files",
    "file read": "Reading a file",
    "file publish": "Publishing a file",
    "doc read": "Reading a doc",
    "doc list": "Reading docs",
    "doc write": "Writing a doc",
    "page publish": "Publishing a page",
    "pipeline list": "Reading pipelines",
    "pipeline show": "Reading a pipeline",
    "thread show": "Reading a thread",
    "team show": "Reading the team",
    "needs you": "Checking who is needed",
    "inbox": "Working on the inbox",
    "email": "Working on email",
    "run list": "Reading runs",
    "update create": "Posting an update",
    "health report": "Reporting a problem",
    "health": "Checking health",
    "proposal list": "Reading proposals",
    "audit": "Reading the audit log",
    "db": "Reading a database",
    "find": "Finding a command",
    "settings show": "Reading settings",
    "settings set": "Changing a setting",
    "finance": "Working in Finance",
    "calendar list": "Reading the calendar",
    "calendar search": "Reading the calendar",
    "calendar free": "Reading the calendar",
    "calendar": "Working on the calendar",
    "meeting": "Reading meetings",
    "meetings": "Reading meetings",
    "doc history": "Reading history",
    "doc search": "Searching",
    "context search": "Searching",
    "file search": "Searching",
    "finance search": "Searching",
    "gateway search": "Searching",
    "meeting search": "Searching",
    "thread search": "Searching",
    "settings find": "Searching",
    "tool query search": "Searching",
    "bot list": "Reading bots",
    "bot recent": "Reading bots",
    "bot mail": "Working on a bot's email",
    "bot task model": "Changing a bot's task model",
    "bot": "Working on bots",
    "thread post": "Posting in a thread",
    "thread reply": "Posting in a thread",
    "thread dm": "Opening a direct message",
    "thread task": "Filing a task",
    "thread list": "Reading threads",
    "thread read": "Marking a thread read",
    "thread catch up": "Reading threads",
    "thread": "Working on threads",
    "say": "Sending a message",
    "message mark read": "Marking a message read",
    "message": "Working on messages",
    "chat goal": "Working on a goal",
    "conversation": "Reading the chat",
    "note list": "Reading notes",
    "note": "Working on notes",
    "contacts get": "Reading a contact",
    "contacts history": "Reading a contact",
    "contacts activity": "Reading a contact",
    "contacts find": "Searching contacts",
    "contacts": "Working on contacts",
    "social post": "Posting on social media",
    "social post get": "Reading social media",
    "social post update": "Working on social media",
    "social post delete": "Working on social media",
    "social reply comment": "Sending a social reply",
    "social reply dm": "Sending a social reply",
    "social reply review": "Sending a social reply",
    "social posts": "Reading social media",
    "social comments": "Reading social media",
    "social mentions": "Reading social media",
    "social conversations": "Reading social media",
    "social analytics": "Reading social media",
    "social": "Working on social media",
    "automation runs": "Reading automations",
    "automation recent runs": "Reading automations",
    "automation": "Working on automations",
    "tool find": "Searching for a tool",
    "tool list": "Reading tools",
    "tool index": "Reading tools",
    "tool mine": "Reading tools",
    "tool show": "Reading a tool",
    "tool guide": "Reading a tool guide",
    "tool guide write": "Writing a tool guide",
    "tool guide archive": "Working on tools",
    "tool mine add": "Working on tools",
    "tool mine remove": "Working on tools",
    "tool call": "Using a tool",
    "tool google": "Using Google",
    "tool": "Working on tools",
    "gateway fetch": "Reading a web page",
    "gateway people": "Looking up people",
    "gateway companies": "Looking up companies",
    "gateway places": "Looking up places",
    "gateway image": "Making an image",
    "gateway video": "Making a video",
    "gateway video status": "Checking on a video",
    "gateway email check": "Checking an email address",
    "gateway ads": "Looking up ads",
    "gateway listings": "Looking up listings",
    "gateway reviews": "Looking up reviews",
    "gateway seo": "Looking up search data",
    "gateway social": "Looking up social posts",
    "browser read": "Reading a web page",
    "browser screenshot": "Reading a web page",
    "browser": "Using a browser",
    "file show": "Reading a file",
    "file": "Working on files",
    "doc ask": "Asking the Librarian",
    "doc fetch": "Reading a web page",
    "doc": "Working on docs",
    "page list": "Reading pages",
    "page show": "Reading a page",
    "page": "Working on pages",
    "proposal": "Working on proposals",
    "assistant propose": "Preparing a proposal",
    "assistant proposals": "Reading proposals",
    "assistant read": "Reading the chat",
    "assistant send": "Sending a message",
    "assistant learned": "Reading notes",
    "assistant learn": "Taking a note",
    "pipeline": "Working on pipelines",
    "human": "Working on the team",
    "team": "Working on the team",
    "run": "Working on runs",
    "brief": "Reading the brief",
    "update list": "Reading updates",
    "update show": "Reading an update",
    "update": "Working on updates",
    "risk list": "Reading risks",
    "risk show": "Reading a risk",
    "risk": "Working on risks",
    "availability": "Working on the calendar",
    "call notes": "Reading call notes",
    "call show": "Reading a call",
    "call": "Working on a call",
    "letter send": "Sending a letter",
    "letter": "Working on a letter",
    "mail": "Reading the mail",
    "inbound": "Working on the inbox",
    "outbound send": "Sending a message",
    "credential": "Working on sign-ins",
    "login": "Signing in",
    "access": "Working on access",
    "permissions": "Checking access",
    "repo": "Working on repositories",
    "compute": "Working on computers",
    "computer": "Working on computers",
    "settings": "Working on settings",
    "usage": "Checking usage",
    "feedback": "Working on feedback",
    "decision": "Weighing a decision",
    "listening": "Working on Listening",
    "skill": "Working on skills",
    "support send": "Sending a bug report",
    "support": "Working on support",
    "webhook send": "Sending an event",
    "tag": "Working on tags",
    "changelog mark read": "Marking what changed as read",
    "changelog": "Reading what changed",
    "whoami": "Checking who it is",
}
# A group's other spellings, plural or old (RENAMED in clients/hubcli.py), read as the group.
HUB_GROUPS = {
    "automations": "automation",
    "bots": "bot",
    "computers": "computer",
    "docs": "doc",
    "files": "file",
    "goals": "goal",
    "listen": "listening",
    "notes": "note",
    "risks": "risk",
    "tasks": "task",
    "tools": "tool",
    "updates": "update",
}
# Any other command, so a new one still reads as plain words. It names no command: a stored summary can hold arguments.
HUB_FALLBACK = "Working in Tico"


CLI_NAMES = ("tico", "hub")  # the teamwork CLI, and its old name


def hub_words(text):
    """A Tico CLI call's words, lowercased and split on anything but letters and digits, from a shell summary
    (`tico task show`, or the same under the CLI's old name `hub`) or a Tico MCP tool name (`tico_task_show`, or
    `mcp__tico__tico_task_show` with the harness's server prefix). None for any other tool."""
    words = re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).split()
    if words[:2] == ["mcp", "tico"]:
        words = words[1:]
    elif words[:1] == ["mcp"]:
        return None
    if words[:1] not in (["hub"], ["tico"]):
        return None
    words = words[1:]
    if words[:1] == ["tico"]:  # mcp__tico__tico_<command>
        words = words[1:]
    return words


def hub_phrase(words):
    """The phrase for a hub command's words: the longest of its first three words that is a key, else HUB_FALLBACK."""
    words = [HUB_GROUPS.get(word, word) for word in words[:1]] + words[1:]
    for n in (3, 2, 1):
        phrase = HUB_PHRASES.get(" ".join(words[:n]))
        if phrase:
            return phrase
    return HUB_FALLBACK


def tool_words(name):
    """A tool's own name in plain words, `mcp__peec-ai__list_brands` as `peec ai list brands`, or "a tool"."""
    words = " ".join(re.sub(r"[^A-Za-z0-9]+", " ", name).split())
    if words.lower().startswith("mcp "):
        words = words[4:]
    return words[:TOOL_LABEL_CHARS].strip() or "a tool"


def strip_setup(words):
    """The words after a shell line's setup prefix (`cd web`, `export X=1`, `env X=1`, `source f`, `. f`), so the work
    it sets up is what is named. Assignments are dropped unread. A prefix with nothing after it is kept whole, so a
    bare `cd` still reads `Ran cd`, the last resort."""
    while len(words) > 1 and words[0] in SETUP_WORDS:
        rest = words[1:]
        if words[0] in ("cd", "source", "."):
            # Its one argument (a directory or a file) is skipped unless it is the work itself: `cd npm` is npm.
            if len(rest) > 1 and rest[0] not in CLI_NAMES and rest[0] not in SHELL_PROGRAMS:
                rest = rest[1:]
        else:
            while rest and "=" in rest[0]:
                rest = rest[1:]
        if not rest:
            break
        words = rest
    return words


def shell_label(summary):
    """A shell call's label from its summary, or None when the summary is neither a hub command nor one program from
    SHELL_PROGRAMS. A setup prefix (`cd web &&`) is skipped first, so `cd web && tico task list` reads as the hub command.
    A hub command's summary is `hub` and its command path (the runner checks the path against the CLI's command list):
    its phrase (hub_phrase)."""
    words = strip_setup(summary.split())
    if words[:1] and words[0] in CLI_NAMES:
        return hub_phrase(hub_words(" ".join(words)) or [])
    if len(words) == 1 and words[0] in SHELL_PROGRAMS:
        return "Ran " + words[0]
    return None


def tool_label(payload):
    """What a tool call does, in a few plain words: a hub command's phrase, else "Ran" and the program or the tool's own
    name. A shell call names only a hub command or a known program; its summary's arguments, paths and output are never
    shown."""
    name = str(payload.get("tool") or payload.get("name") or "")
    if re.sub(r"[^A-Za-z0-9]+", " ", name).strip().lower() in SHELL_TOOLS:
        summary = " ".join(str(payload.get("summary") or "").split())
        return shell_label(summary) or "Ran " + tool_words(name)
    words = hub_words(name)
    return "Ran " + tool_words(name) if words is None else hub_phrase(words)


def reply_parts(rows):
    """The pieces of a run's live reply, in order: [{kind, text, at}], from its attempt events
    (kind, payload, created).

    A message is one piece however it arrived. Its deltas type into a piece as they come, so they
    join with nothing between them; the message that ends it (which holds its whole text) replaces
    what they typed; and the next delta or message starts a new piece. A closing message that only
    repeats the piece before it adds nothing. A tool call is a short piece of its own (its label,
    never its arguments or output) and ends the piece being typed. A text piece the bot wrote just
    before a tool call is `progress`; the others are `reply`. A model's thinking is not the reply.
    """
    parts, typing, called = [], None, set()
    for kind, payload, at in rows:
        if kind == "delta":
            if payload.get("delta_kind") == "thought":
                continue
            if typing is None:
                typing = {"kind": "reply", "text": "", "at": at}
                parts.append(typing)
            typing["text"] += str(payload.get("text", ""))
        elif kind == "message":
            text = str(payload.get("text", ""))
            if typing is not None:
                if text.strip():
                    typing["text"] = text
                typing = None
            elif text.strip():
                last = next((p for p in reversed(parts) if p["kind"] != "tool"), None)
                if not last or last["text"].strip() != text.strip():
                    parts.append({"kind": "reply", "text": text, "at": at})
        elif kind == "tool":
            status = str(payload.get("status") or payload.get("state") or payload.get("phase") or "").lower()
            key = payload.get("item_id")
            if status in TOOL_ENDED or (key and key in called) or payload.get("parent_id"):
                continue  # a subagent's own calls are its work, not the reply's
            called.add(key)
            typing = None
            parts.append({"kind": "tool", "text": tool_label(payload), "at": at})
    parts = [{**p, "text": p["text"].strip()} for p in parts]
    parts = [p for p in parts if p["text"]]
    for here, after in zip(parts, parts[1:], strict=False):
        if here["kind"] == "reply" and after["kind"] == "tool":
            here["kind"] = "progress"
    return parts


def seconds(start, end):
    a, b = H.parse_ts(start), H.parse_ts(end)
    return int((b - a).total_seconds()) if a and b else None


def readable(fn):
    try:
        fn()
        return True
    except Problem:
        return False


def task_refs(message):
    for key, values in (message.get("refs") or {}).items():
        if "task" in key.lower():
            yield from (v for v in (values if isinstance(values, list) else [values]) if isinstance(v, str) and v)


def mark_runs(c, messages):
    """Say which run handled each message, on the message itself.

    A message a bot's run was started for is `run.state` "started_run"; one that was folded into a
    run already working is "added_to_run", and `run` names that run's job and attempt either way.
    A bot's reply carries `run` (the run that wrote it) and `answers`, every message that run
    handled, both saved with the reply when the run completed (`refs.run`, `refs.answers`).
    Who was folded in is `attempt_inputs`, which the hub keeps, so it needs nothing new stored;
    a message from before this, or one no run has taken yet, simply has no `run`.
    """
    ids = [m["id"] for m in messages]
    taken = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        for row in c.execute(
            "SELECT j.message_id,j.id AS job_id,j.attempt_id,a.job_id AS run_job,"
            " EXISTS(SELECT 1 FROM attempt_inputs i WHERE i.message_id=j.message_id AND i.attempt_id=j.attempt_id) AS folded"
            " FROM jobs j JOIN attempts a ON a.id=j.attempt_id WHERE j.message_id IN (%s)" % ",".join("?" * len(chunk)),
            tuple(chunk),
        ):
            if row["folded"] or row["run_job"] == row["job_id"]:  # not a notice another run merely coalesced
                taken[row["message_id"]] = {
                    "job_id": row["run_job"],
                    "attempt_id": row["attempt_id"],
                    "state": "added_to_run" if row["folded"] else "started_run",
                }
    for m in messages:
        refs = m.get("refs") or {}
        if isinstance(refs.get("run"), dict) and isinstance(refs.get("answers"), list):
            m["run"], m["answers"] = dict(refs["run"]), list(refs["answers"])
        elif m["id"] in taken:
            m["run"] = taken[m["id"]]
    return messages


def mark_delivery(c, messages):
    """Say what happens to a message still queued while its bot answers in the same conversation.

    `delivery.mode` is "steer" when the bot's harness writes it into the running turn (`steer`), "next_turn" when
    it waits for that turn to end (its harness cannot steer, or it was sent with queue: backend/delivery.py), and
    "redirect" once its sender chose Stop and redirect. `delivery.attempt_id`
    is the running turn. A message a run took already has `run` instead (mark_runs)."""
    pending = {m["id"]: m for m in messages if "run" not in m and str(m.get("recipient_id", "")).startswith("bot:")}
    if not pending:
        return
    from .harnesses import steers

    ids, configs = list(pending), {}
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        for row in c.execute(
            "SELECT j.message_id,j.bot_id,j.redirect,json_extract(m.refs,'$.delivery') AS way,(SELECT a.id FROM attempts a JOIN jobs aj ON aj.id=a.job_id"
            " JOIN messages am ON am.id=aj.message_id WHERE a.bot_id=j.bot_id AND a.state IN ('leased','running')"
            " AND (am.conversation_id=m.conversation_id OR EXISTS(SELECT 1 FROM attempt_conversations ac"
            " WHERE ac.attempt_id=a.id AND ac.conversation_id=m.conversation_id)) ORDER BY a.created_at LIMIT 1) AS live"
            " FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.state='queued'"
            " AND j.message_id IN (%s)" % ",".join("?" * len(chunk)),
            tuple(chunk),
        ):
            if not row["live"]:
                continue
            if row["bot_id"] not in configs:
                config = BS.one(c, row["bot_id"])
                configs[row["bot_id"]] = json.loads(config[0]) if config else {}
            config = configs[row["bot_id"]]
            mode = (
                "redirect"
                if row["redirect"]
                else "steer"
                if row["way"] != "queue" and steers(config, config.get("runtime"))
                else "next_turn"
            )
            pending[row["message_id"]]["delivery"] = {"attempt_id": row["live"], "mode": mode}


def mark_prompts(c, messages):
    """Say who started the run that sent a bot's loose message to a person, on the message itself.

    A reply carries `in_reply_to` and `refs.turn_id`; a message a bot sends with a tool while it works
    carries neither. When that run was started by another bot's message ("From Dots: ..."), the chat
    folds it with the other side traffic instead of showing it as the bot talking to you. `prompted_by`
    is only the kind of sender ("bot", "keeper" or "person"), never who or what they wrote, and a run
    that took in any person's message counts as the person's. A bot's runs overlap only across task
    lanes (one_active_attempt_per_lane), so the run is the latest one whose time span holds the message.
    """
    loose = [
        m
        for m in messages
        if str(m.get("sender_id", "")).startswith("bot:")
        and str(m.get("recipient_id", "")).startswith("human:")
        and m.get("kind") in ("say", "notice")
        and not m.get("in_reply_to")
        and not (m.get("refs") or {}).get("turn_id")
    ]
    if not loose:
        return
    bots = sorted({m["sender_id"][4:] for m in loose})
    lo, hi = min(m["created_at"] for m in loose), max(m["created_at"] for m in loose)
    marks = ",".join("?" * len(bots))
    # A run is either finished or live, so each half reads by its own index (attempts_bot_finished, and the few live
    # runs of attempts_live_lease): an OR of the two reads every run these bots ever had.
    columns = (
        "SELECT a.bot_id,a.state,coalesce(a.started_at,a.created_at) AS began,a.finished_at,t.sender_id,"
        " EXISTS(SELECT 1 FROM attempt_inputs i JOIN messages im ON im.id=i.message_id"
        f"  WHERE i.attempt_id=a.id AND {H.in_person_name_sql('im')}) AS person"
        " FROM attempts a"
    )
    joined = (
        " JOIN jobs j ON j.id=a.job_id JOIN messages t ON t.id=j.message_id"
        f" WHERE a.bot_id IN ({marks}) AND coalesce(a.started_at,a.created_at)<=?"
    )
    runs = c.execute(
        f"{columns}{joined} AND a.finished_at>=? UNION ALL {columns} INDEXED BY attempts_live_lease{joined}"
        " AND a.finished_at IS NULL AND a.state IN ('leased','running')",
        (*bots, hi, lo, *bots, hi),
    ).fetchall()
    # A run that failed before it started has no `finished_at`; only a live one is open-ended.
    runs = sorted(runs, key=lambda r: r["began"], reverse=True)
    for m in loose:
        run = next(
            (
                r
                for r in runs
                if "bot:" + r["bot_id"] == m["sender_id"]
                and r["began"] <= m["created_at"]
                and (
                    r["finished_at"] is None
                    and r["state"] in ("leased", "running")
                    or r["finished_at"] is not None
                    and m["created_at"] <= r["finished_at"]
                )
            ),
            None,
        )
        if not run:
            continue
        sender = str(run["sender_id"] or "")
        m["prompted_by"] = (
            "person"
            if run["person"] or sender.startswith("human:")
            else "bot"
            if sender.startswith("bot:")
            else "keeper"
        )


# Windows per statement: a compound SELECT has at most 500 parts (SQLITE_MAX_COMPOUND_SELECT).
WINDOWS_AT_ONCE = 100


def _run_windows(turns):
    """What each run did is looked up within its own time, by its bot: one window per bot's runs (overlapping ones
    joined), never the span from a thread's first run to its last, which on a busy agent's task is weeks of its
    messages read to find a few (10 s on a task page). Returns `within(c, select, actor, at)`: the rows of `select`
    (ending in its WHERE) in some window, each window its own seek on an index of (actor, ..., at)."""
    windows = []
    for t in sorted(turns.values(), key=lambda t: ("bot:" + t["bot_id"], t["from"])):
        actor = "bot:" + t["bot_id"]
        if windows and windows[-1][0] == actor and t["from"] <= windows[-1][2]:
            windows[-1][2] = max(windows[-1][2], t["to"])
        else:
            windows.append([actor, t["from"], t["to"]])

    def within(c, select, actor, at):
        # one SELECT per window, joined: an OR of the windows lets the planner seek only the actor when the windows
        # share it, and read every message it ever sent
        one = f"{select} {actor}=? AND {at} BETWEEN ? AND ?"
        for n in range(0, len(windows), WINDOWS_AT_ONCE):
            part = windows[n : n + WINDOWS_AT_ONCE]
            yield from c.execute(" UNION ALL ".join([one] * len(part)), [v for w in part for v in w])

    return within


STEP_COUNTS_KEPT = 4096
# Each kept count holds the names its steps could mean a task by, so they are bounded in bytes too. A run with more than
# STEP_NAMES_LONGEST of them keeps none, and is counted again whenever a task comes or goes.
STEP_NAMES_BYTES = 16 * 1024 * 1024
STEP_NAMES_LONGEST = 256 * 1024
# The states no step is added in or taken from: an `expired` run still gets its late output, and a held late reply
# takes its text out again (Execution.forget_held_reply).
SETTLED = ("completed", "failed", "interrupted")


def forget_step_counts(c):
    """Call it in the transaction that rewrites the stored steps of a run that may have ended. The counter commits or
    rolls back with the rewrite, so a reader still on the steps from before cannot share its counts with a later one."""
    c.execute("INSERT INTO row_clock VALUES('step_edits',1) ON CONFLICT(name) DO UPDATE SET value=row_clock.value+1")


def _step_counts(c, reader, turns):
    """{run: (steps, tool calls)} of `turns`, from the steps `reader` may read. A settled run's whole counts are shared
    between requests with the tasks its steps name, and only a reader who may read every one of those now is given them;
    anyone else's are counted from the rows. A run whose steps name a page or a meeting is never shared. What the steps
    name moves only with the pages' identities and the tasks that exist (the `refs` counter), which any new task or room
    moves: the kept names are then looked up again (`_named_now`), not the steps read again."""
    from . import files

    cache, values = getattr(c, "row_cache", None), read_cache.cache(c)
    # settled: {run: what its kept counts must match}; kept: {run: _Kept}
    settled, kept, hits, counts, refs = {}, OrderedDict(), {}, {}, 0
    if cache is not None and values is not None and not row_clock._written(c):
        clocks = row_clock.counters(c, values)
        moved, refs = (clocks["page_identities"], clocks.get("step_edits", 0)), clocks["refs"]
        settled = {
            aid: (*moved, t["state"], t["finished_at"])
            for aid, t in turns.items()
            if t["finished_at"] and t["state"] in SETTLED
        }
        with cache.lock:
            kept = cache.values.setdefault("step_counts", kept)
            for aid, mark in settled.items():
                if aid in kept and kept[aid].mark == mark and (kept[aid].refs == refs or kept[aid].names is not None):
                    kept.move_to_end(aid)
                    hits[aid] = kept[aid]
    if hits:
        tasks = _named_now(c, cache, kept, hits, refs)
        privacy.prime_references(c, [sorted(set().union(*tasks.values()))])
        counts = {aid: hits[aid].counts for aid in hits if privacy.readable(c, reader, tasks[aid])}
    left = [aid for aid in turns if aid not in counts]
    if not left:
        return counts
    step_rows = c.execute(
        f"SELECT attempt_id,kind,payload,created_at FROM attempt_events WHERE attempt_id IN "
        f"({','.join('?' * len(left))}) AND {STEP_EVENTS} ORDER BY attempt_id,seq",
        left,
    ).fetchall()
    # Each step names its tool calls by id, a new string per step, and its run by id: look up the tasks they could name
    # in one pass, not one query per step (or per run).
    steps = [dict(row) for row in step_rows]
    decoded = [e | {"payload": json.loads(e["payload"])} for e in steps]
    privacy.prime_references(c, decoded)
    meetings = privacy.meeting_sources(c)
    events, named = {aid: [] for aid in left}, {aid: set() for aid in left}
    for e, d in zip(steps, decoded, strict=True):
        aid = e["attempt_id"]
        # `d`, not `e`: a meeting named inside the payload keeps the run unshared too, though it hides no step.
        if files.page_references(d, c) or meetings.references(d):
            settled.pop(aid, None)
            shown = privacy.content_readable(c, reader, e, d)
        else:
            # With no page and no meeting named, the tasks are all that privacy.content_readable checks.
            tasks = privacy.references(c, d)
            named[aid] |= tasks
            shown = privacy.readable(c, reader, tasks)
            if not shown:
                settled.pop(aid, None)  # this reader's count leaves a step out
        if shown:
            events[aid].append((e["kind"], d["payload"], e["created_at"]))
    for aid in left:
        built = build_steps(events[aid])
        counts[aid] = (len(built), sum(s["kind"] == "tool" for s in built))
    if cache is not None and (fresh := [aid for aid in left if aid in settled]):
        candidates = {aid: set() for aid in fresh}
        for d in decoded:
            if d["attempt_id"] in candidates:
                # Every name privacy.references looked up in the step, but for its time, which is no task's id.
                privacy._candidates({**d, "created_at": None}, candidates[d["attempt_id"]])
        found = {}
        for aid in fresh:
            names = " ".join(sorted(candidates[aid]))  # one text, a fraction of a set's memory: no name has a space
            found[aid] = _Kept(
                settled[aid],
                counts[aid],
                frozenset(named[aid]),
                refs,
                names if len(names) <= STEP_NAMES_LONGEST else None,
            )
        with cache.lock:
            for aid in fresh:
                # A reader on an older snapshot leaves the same count looked up later as it is.
                if aid not in kept or kept[aid].mark != settled[aid] or refs >= kept[aid].refs:
                    kept[aid] = found[aid]
                kept.move_to_end(aid)
            held = sum(len(entry.names or "") for entry in kept.values())
            while len(kept) > STEP_COUNTS_KEPT or held > STEP_NAMES_BYTES:
                held -= len(kept.popitem(last=False)[1].names or "")
    return counts


class _Kept(NamedTuple):
    """A settled run's whole counts, shared between requests."""

    mark: tuple[Any, ...]  # the counters and the end they were counted at
    counts: tuple[int, int]  # (steps, tool calls)
    tasks: frozenset[str]  # the tasks its steps named at `refs`, and any one they named before
    refs: int  # the `refs` counter `tasks` was looked up at
    names: str | None  # every name in its steps that could be a task's id, None when there are too many


def _named_now(c, cache, kept, hits, refs):
    """{run: the tasks its steps name} for the kept counts `hits`, as this snapshot has them. A count looked up at
    another `refs` looks its names up again: a task may have come to exist under one of them. A task that is gone stays
    in the answer, so no reader passes for it and the run is counted from its steps."""
    stale = {aid: set(entry.names.split()) for aid, entry in hits.items() if entry.refs != refs}
    exist = set()
    for part in H.chunks(sorted(set().union(*stale.values()))):
        exist.update(
            tid for (tid,) in c.execute(f"SELECT id FROM tasks WHERE id IN ({','.join('?' * len(part))})", part)
        )
    tasks = {aid: hits[aid].tasks | (stale[aid] & exist) if aid in stale else hits[aid].tasks for aid in hits}
    with cache.lock:
        for aid in stale:
            # Only forward: a reader still on an older snapshot leaves a later lookup as it is.
            if refs > hits[aid].refs and kept.get(aid) is hits[aid]:
                kept[aid] = hits[aid]._replace(tasks=frozenset(tasks[aid]), refs=refs)
    return tasks


def annotate(c, auth, who, messages, *, filtered=False):
    """Add `run` (which run handled it), `ref_tasks`, `prompted_by` on a bot's loose message to a person,
    and, on a bot's reply, what the run did to messages this reader may already see. `filtered`: the caller read
    `messages` in this snapshot under this reader's own check (privacy.page, H.task_comments with `actor`), so they
    are not checked again."""
    if not filtered:
        messages[:] = privacy.readable_messages(c, privacy.actor(who), messages)
    mark_runs(c, messages)
    mark_delivery(c, messages)
    mark_prompts(c, messages)
    titles = {}
    refs = {v for m in messages for v in task_refs(m)}
    H.prime_tasks(c, refs, with_tags=False)
    for tid in refs:
        task = H.task_untagged(c, tid)
        if task and readable(lambda task=task: auth.task_row(c, who, task)):
            titles[tid] = {"title": task["title"], "owner_id": task["owner_id"], "status": task["status"]}
    for m in messages:
        known = {v: titles[v] for v in task_refs(m) if v in titles}
        if known:
            m["ref_tasks"] = known
    replies = {
        m["refs"]["turn_id"]: m
        for m in messages
        if str(m.get("sender_id", "")).startswith("bot:") and (m.get("refs") or {}).get("turn_id")
    }
    if not replies:
        return messages
    marks = ",".join("?" * len(replies))
    turns = {
        r["id"]: dict(r)
        for r in c.execute(
            f"SELECT id,bot_id,state,created_at,started_at,finished_at FROM attempts WHERE id IN ({marks})",
            tuple(replies),
        )
    }
    # What a bot did to answer is its run log: Read. Someone who may only write to it gets the answer.
    access = auth.bot_accesses(c, who, sorted({t["bot_id"] for t in turns.values()}))
    turns = {
        aid: t
        for aid, t in turns.items()
        if access.get(t["bot_id"], auth.FULL)["read"] and privacy.attempt_readable(c, privacy.actor(who), aid)
    }
    replies = {aid: m for aid, m in replies.items() if aid in turns}
    if not turns:
        return messages
    for t in turns.values():
        t["from"], t["to"] = t["started_at"] or t["created_at"], t["finished_at"] or H.now()
    within = _run_windows(turns)

    def owner_of(actor, at):
        return next(
            (aid for aid, t in turns.items() if "bot:" + t["bot_id"] == actor and t["from"] <= at <= t["to"]), None
        )

    did = {aid: [] for aid in turns}
    # Each kind of row is checked on its own by the reader's rules; what those checks read (the links' tasks, the rooms,
    # the messages and what they reply to) is read together first, as a long run files and sends dozens. A filed task
    # is checked from its own row, which is whole, so nothing is read ahead for it.
    for row in within(c, f"SELECT * FROM {H.TASKS} tasks WHERE", "requester_id", "created_at"):
        aid = owner_of(row["requester_id"], row["created_at"])
        if aid and readable(lambda row=row: auth.task_row(c, who, dict(row))):
            did[aid].append(
                {
                    "kind": "task",
                    "task_id": row["id"],
                    "title": row["title"],
                    "owner_id": row["owner_id"],
                    "at": row["created_at"],
                }
            )
    links = list(
        within(
            c,
            "SELECT l.*,t.owner_id,t.requester_id,t.id AS tid FROM task_links l JOIN tasks t ON t.id=l.task_id WHERE",
            "l.added_by",
            "l.created_at",
        )
    )
    H.prime_tasks(c, {row["tid"] for row in links}, with_tags=False)
    for row in links:
        aid = owner_of(row["added_by"], row["created_at"])
        if aid and readable(lambda row=row: auth.task(c, who, row["tid"], tags=False)):
            did[aid].append({"kind": "link", "url": row["url"], "title": row["title"] or "", "at": row["created_at"]})
    rooms_of = {aid: replies[aid]["conversation_id"] for aid in turns}
    sent = []
    for row in within(
        c,
        "SELECT id,conversation_id,sender_id,recipient_id,kind,body,created_at FROM messages "
        "WHERE kind IN ('ask','say') AND deleted_at IS NULL AND",
        "sender_id",
        "created_at",
    ):
        aid = owner_of(row["sender_id"], row["created_at"])
        if not aid or row["conversation_id"] == rooms_of[aid] or row["recipient_id"] == row["sender_id"]:
            continue
        sent.append((aid, row))
    privacy.prime_rooms(c, {row["conversation_id"] for _, row in sent})
    sent = [
        (aid, row) for aid, row in sent if readable(lambda row=row: auth.conversation(c, who, row["conversation_id"]))
    ]
    privacy.prime_messages(c, list(H.prime_messages(c, {row["id"] for _, row in sent}).values()))
    for aid, row in sent:
        if privacy.message_readable(c, privacy.actor(who), row):
            did[aid].append(
                {
                    "kind": row["kind"],
                    "to": row["recipient_id"],
                    "text": clip(row["body"], 160),
                    "at": row["created_at"],
                }
            )
    for row in within(c, "SELECT created_at,actor,rule,detail FROM refusals WHERE", "actor", "created_at"):
        aid = owner_of(row["actor"], row["created_at"])
        if aid:
            detail = (json.loads(row["detail"] or "{}") or {}).get("detail") or ""
            did[aid].append(
                {"kind": "refused", "rule": row["rule"], "text": clip(detail, 200), "at": row["created_at"]}
            )
    counts = _step_counts(c, privacy.actor(who), turns)
    for aid, t in turns.items():
        steps, tool_calls = counts[aid]
        replies[aid].setdefault("run", {}).update(
            did=sorted(did[aid], key=lambda d: d["at"]),
            steps=steps,
            tool_calls=tool_calls,
            took_s=seconds(t["started_at"], t["finished_at"]),
        )
    return messages


router = api_routing.router()


@router.get("/api/v2/turns/{aid}/steps")
def turn_steps(request: Request, aid: str, deps: Injected):
    """A turn's work, one line per step. Readable by whoever can read the room it answered, and by the bots
    above its bot on the org chart (`Auth.run_conversation`)."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        row = c.execute(
            "SELECT a.*,j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
            "JOIN messages m ON m.id=j.message_id WHERE a.id=?",
            (aid,),
        ).fetchone()
        message = row and H.message(c, row["message_id"])
        if not message:
            raise Problem("not_found", "Turn not found", 404)
        auth.run_conversation(c, who, row["bot_id"], message)
        privacy.require_attempt(c, who, aid)
        auth.require_read(c, who, row["bot_id"])
        events = [
            (r["kind"], json.loads(r["payload"]), r["created_at"])
            for r in c.execute(
                f"SELECT kind,payload,created_at FROM attempt_events WHERE attempt_id=? AND {STEP_EVENTS} ORDER BY seq",
                (aid,),
            )
            if privacy.content_readable(c, privacy.actor(who), dict(r))
        ]
        # A live run of a bot org rules apply to keeps what it says out until its reply is checked and delivered
        # (backend/org_rule_check.py): its tool steps only, as the room's live view shows it.
        from .org_rule_check import hides_run

        if hides_run(c, row):
            events = [e for e in events if e[0] == "tool"]
        steps = build_steps(events)
        return {
            "turn_id": aid,
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "took_s": seconds(row["started_at"], row["finished_at"]),
            "tool_calls": sum(s["kind"] == "tool" for s in steps),
            "steps": steps,
        }
