"""`tico compute`: run a command on a computer of the Pool, and its MCP tools (backend/compute_jobs.py)."""

import argparse
import base64
import io
import shlex
import tarfile
from pathlib import Path
from urllib.parse import quote

from clients.cli_spec import Arg, Command, Group
from clients.commands._registry import tool
from clients.commands._schemas import _key, _s

FILES_MAX = 10_000_000
JOB = {"job": _s("Job id")}
RUN = {
    "command": _s("The shell command. It starts in the folder of the files sent; what it writes to $OUT comes back"),
    "about": _s("What it is for and what it needs, in plain words"),
    "name": _s("A short name"),
    "memory_gb": {"type": "number", "description": "Memory it needs, in GB (2)"},
    "disk_gb": {"type": "number", "description": "Free disk it needs, in GB (5)"},
    "hours": {"type": "number", "description": "Hours it may run (1, at most 24)"},
    "docker": {
        "type": "boolean",
        "description": "It needs Docker: only a Tico machine, or a computer that keeps Docker under a memory limit, takes it. Run containers as your own user (--user) so the files they leave can be deleted",
    },
    "restartable": {
        "type": "boolean",
        "description": "It is safe to run again from the start or from its own files after a restart or a lost computer. Without it, a job cut off once it may have begun ends failed, and you look at what it did before you retry",
    },
    "repo": _s("A private repository to fetch, as owner/name, that you can read yourself. Needs ref"),
    "ref": _s("The full 40-character commit of repo to start in. The job gets its files, never a credential"),
    "pool": _s("For an owner or admin: the Pool. An agent uses its own"),
}


def path(args, more=""):
    return "compute/jobs/" + quote(args["job"], safe="") + more


@tool(
    "tico_compute_run",
    "Run a command on the Pool's least busy computer with room; it waits when none has any. Use it for long or heavy "
    "work instead of your own turn. It has no Tico token or saved credentials. Cut off by a restart it ends failed, unless "
    "you say it is restartable: then it runs again, so make it pick up where it stopped.",
    RUN,
    required=("command",),
    writes=True,
)
def compute_run(api, args):
    return api.post("compute/jobs", {k: args[k] for k in RUN if args.get(k) is not None}, key=_key(args))


MOVE = {k: RUN[k] for k in ("about", "memory_gb", "disk_gb")} | {
    "docker": {"type": "boolean", "description": "It needs Docker: only a computer where Docker works will do"}
}


@tool(
    "tico_compute_move",
    "Ask to work on a computer with more room, when your own turns need it (a big checkout, a build). Commit and push "
    "first: only what is on GitHub comes along. Then end your turn: you move once a computer has the room, and are "
    "woken there on the same task or chat to go on. For one heavy command use tico_compute_run instead.",
    MOVE,
    writes=True,
)
def compute_move(api, args):
    return api.post("compute/moves", {k: args[k] for k in MOVE if args.get(k) not in (None, False)}, key=_key(args))


@tool(
    "tico_compute_list",
    "List your compute jobs, newest first.",
    {"offset": {"type": "integer", "minimum": 0, "description": "Next offset from the previous page"}},
)
def compute_list(api, args):
    return api.get("compute/jobs", offset=args.get("offset", 0))


@tool("tico_compute_show", "Show a job: its state, why it waits, its computer and the end of its log.", JOB, ("job",))
def compute_show(api, args):
    return api.get(path(args))


@tool("tico_compute_stop", "Stop a job.", JOB, ("job",), writes=True)
def compute_stop(api, args):
    return api.post(path(args, "/stop"), {}, key=_key(args))


@tool("tico_compute_get", "The files a finished job left in $OUT, as a base64 tar.gz.", JOB, ("job",))
def compute_get(api, args):
    return api.get(path(args, "/output"))


def packed(folder):
    """The folder as a tar.gz, without .git; too large is refused here, before anything is sent."""
    root = Path(folder)
    if not root.is_dir():
        raise ValueError(f"{folder} is not a folder")
    held = io.BytesIO()
    with tarfile.open(fileobj=held, mode="w:gz") as tar:
        tar.add(root, arcname=".", filter=lambda i: None if ".git" in Path(i.name).parts else i)
    if held.tell() > FILES_MAX:
        raise ValueError("Files are at most 10 MB packed; have the command fetch larger data itself")
    return base64.b64encode(held.getvalue()).decode()


def run_here(client, args, words=(), files=None):
    """One word is a shell line as written; several are a command and its arguments, each kept as one."""
    words = words[1:] if words[:1] == ["--"] else words
    # An unset flag is False, and a server from before one refuses the word itself.
    body = {k: args[k] for k in RUN if args.get(k) not in (None, False)}
    body["command"] = words[0] if len(words) == 1 else shlex.join(words)
    if files:
        body["files_base64"] = packed(files)
    return client.post("compute/jobs", body, key=_key(args))


def get_here(client, args, out="."):
    data = base64.b64decode(compute_get(client, args)["output_base64"])
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        names = [m.name for m in tar.getmembers() if m.isfile()]
        # The job's files are its own words: the filter refuses a path or link that leaves the folder.
        tar.extractall(out, filter="data")
    return {"saved": str(Path(out).resolve()), "files": names[:200], "count": len(names)}


CLI = (
    Group("compute", "run commands on the Pool's computers"),
    Command(
        "compute run",
        "run a command on the Pool's least busy computer",
        args=(
            Arg("words", nargs=argparse.REMAINDER, local=True, positional=True, help="-- then the command"),
            Arg("files", flag="--files", local=True, help="a folder to send, at most 10 MB packed"),
            Arg("memory_gb", flag="--memory"),
            Arg("disk_gb", flag="--disk"),
        ),
        omit=("command",),
        run=run_here,
        example="tico compute run --about 'Count listings' --memory 4 --hours 2 --files job -- python3 count.py",
    ),
    Command(
        "compute move",
        "move yourself to a computer with more room",
        args=(Arg("memory_gb", flag="--memory"), Arg("disk_gb", flag="--disk")),
        example="tico compute move --about 'Build the full site' --disk 80",
    ),
    Command("compute list", "list your jobs", example="tico compute list"),
    Command("compute show", "show a job and its log", example="tico compute show 1f2e3d4c"),
    Command("compute stop", "stop a job", example="tico compute stop 1f2e3d4c"),
    Command(
        "compute get",
        "save the files a job left in $OUT",
        args=(Arg("out", flag="--out", local=True, default=".", help="the folder to save them in"),),
        run=get_here,
        example="tico compute get 1f2e3d4c --out results",
    ),
)
