"""Permissions inspection (backend/permissions_view.py): `tico permissions` CLI and read-only MCP tools.

Reads are offered to every caller; the server enforces S13 anti-leak scoping (self, org-chart subordinates,
or Owner/Admin; 404 for unseen Private bots or out-of-scope actors and resources) and marks chain-only
reads as `Org chart (direct access)`.
"""

from urllib.parse import quote

from clients.cli_spec import Arg, Command, Group
from clients.commands._registry import tool
from clients.commands._schemas import _s

RESOURCE_KINDS = ("bot", "task", "thread", "page", "credential", "repo", "tool", "group", "meeting")
ACTIONS = ("see", "read", "write", "manage")
CHAIN_LABEL = "Org chart (direct access)"

ACTOR = _s("Actor id (`me`, `human:<id>`, `bot:<slug>`, or bare id)")
KIND = _s("Resource kind", enum=list(RESOURCE_KINDS))
RESOURCE_ID = _s("Resource id (for repos, `owner/name`)")
ACTION = _s("Action to check (default `read`)", enum=list(ACTIONS))


@tool(
    "tico_permissions_me",
    "Inspect your own permissions: what you can see, access, manage, and which credentials, tools, repos, pages, "
    "mailboxes, and calendars you hold.",
    {},
    pack='core',
)
def permissions_me(api, args):
    return api.get("permissions/me")


@tool(
    "tico_permissions_show",
    "Inspect what an actor can see, access, and manage. Allowed for yourself, org-chart subordinates, or Owner/Admin; "
    "returns 404 for unseen Private bots or out-of-scope actors.",
    {"actor": ACTOR},
    required=("actor",),
    pack='core',
)
def permissions_show(api, args):
    return api.get("permissions/subject/" + quote(str(args["actor"]), safe=""))


@tool(
    "tico_permissions_resource",
    "Inspect who can see, read, write, or manage a resource (`bot`, `task`, `thread`, `page`, `credential`, `repo`, "
    "`tool`, `group`, `meeting`). Returns 404 if you cannot read the resource; hides unseen actors.",
    {"kind": KIND, "id": RESOURCE_ID},
    required=("kind", "id"),
    pack='core',
)
def permissions_resource(api, args):
    kind = quote(str(args["kind"]), safe="")
    ident = quote(str(args["id"]), safe="/")
    return api.get(f"permissions/resource/{kind}/{ident}")


@tool(
    "tico_permissions_check",
    "Explain whether an actor can perform an action (`see`, `read`, `write`, `manage`) on a resource, naming the "
    "source and whether access is `Org chart (direct access)`.",
    {"actor": ACTOR, "kind": KIND, "id": RESOURCE_ID, "action": ACTION},
    required=("actor", "kind", "id"),
    pack='core',
)
def permissions_check(api, args):
    return api.get(
        "permissions/explain",
        actor=args["actor"],
        kind=args["kind"],
        id=args["id"],
        action=args.get("action") or "read",
    )


def _levels(entry):
    return "/".join(k for k in ("see", "read", "write", "manage") if entry.get(k)) or "none"


def _render_subject(_args, result):
    subj = result.get("subject") or {}
    via = result.get("inspected_via") or "self"
    header = f"{subj.get('name', subj.get('actor', ''))} ({subj.get('actor', '')}, {subj.get('role', '')})"
    if result.get("chain_browser_only") or via == CHAIN_LABEL:
        header += f" [{CHAIN_LABEL}]"
    lines = [header]
    manages = result.get("manages") or []
    if manages:
        lines.append(f"Manages ({len(manages)}): " + ", ".join(m.get("actor", "") for m in manages))
    groups = result.get("groups") or []
    if groups:
        lines.append(f"Groups ({len(groups)}):")
        for g in groups:
            role_note = " [member]" if g.get("member") else ""
            lines.append(f"  - {g.get('name') or g.get('id')} ({g.get('id')}): {_levels(g)}{role_note}")
    bots = result.get("bots") or []
    if bots:
        lines.append(f"Bots ({len(bots)}):")
        for b in bots:
            tag = f" [{CHAIN_LABEL}]" if b.get("chain_browser_only") else ""
            lines.append(f"  - {b.get('bot')}: {_levels(b)} ({b.get('source', '')}){tag}")
    for label, key, fmt in (
        (
            "Credentials",
            "credentials",
            lambda x: f"{x.get('name')} ({x.get('id')}): {x.get('level')} [{x.get('source')}]",
        ),
        ("Tools", "tools", lambda x: f"{x.get('name')} ({x.get('id')}): {x.get('level')} [{x.get('source')}]"),
        ("Repos", "repos", lambda x: f"{x.get('full_name')}: {x.get('access')} [{x.get('source')}]"),
        ("Pages", "pages", lambda x: f"{x.get('title')} ({x.get('id')}): {x.get('source')}"),
        (
            "Mailboxes",
            "mailboxes",
            lambda x: f"{x.get('address')} ({x.get('kind')}): {x.get('level')} [{x.get('source')}]",
        ),
        ("Calendars", "calendars", lambda x: f"{x.get('name')}: {x.get('level')} [{x.get('source')}]"),
    ):
        rows = result.get(key) or []
        if rows:
            lines.append(f"{label} ({len(rows)}):")
            for item in rows:
                lines.append("  - " + fmt(item))
    return "\n".join(lines)


def _render_resource(_args, result):
    lines = [
        f"{result.get('kind')}:{result.get('id')} — {result.get('title', '')} ({result.get('audience_mode', '')})",
    ]
    entries = result.get("entries") or []
    if not entries:
        lines.append("No visible actors have access.")
        return "\n".join(lines)
    for e in entries:
        tag = f" [{CHAIN_LABEL}]" if e.get("chain_browser_only") else ""
        lines.append(f"  - {e.get('actor')} ({e.get('name')}): {_levels(e)} — {e.get('source', '')}{tag}")
    return "\n".join(lines)


def _render_check(_args, result):
    verdict = "ALLOW" if result.get("allowed") else "DENY"
    tag = f" [{CHAIN_LABEL}]" if result.get("chain_browser_only") else ""
    return (
        f"{verdict}: {result.get('actor')} {result.get('action')} {result.get('kind')}:{result.get('id')} "
        f"— {result.get('reason', '')}{tag}"
    )


CLI = (
    Group("permissions", "inspect who can see, read, write, and manage actors and resources"),
    Command(
        "permissions me",
        "inspect your own permissions and held resources",
        example="tico permissions me",
        render=_render_subject,
    ),
    Command(
        "permissions show",
        "inspect what an actor can see, access, and manage",
        example="tico permissions show bot:scout",
        render=_render_subject,
    ),
    Command(
        "permissions resource",
        "inspect who can see, read, write, or manage a resource",
        example="tico permissions resource bot scout",
        render=_render_resource,
    ),
    Command(
        "permissions check",
        "explain whether an actor may perform an action on a resource",
        args=(Arg("action", positional=True, nargs="?", default="read"),),
        example="tico permissions check human:alice bot scout read",
        render=_render_check,
    ),
)
