# pyright: strict
"""The answers of the Tools routes (backend/website_tools.py, api_tools.py, browser_commands.py)."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

from typing_extensions import TypeAliasType

from ._base import answer
from ..models import AccessAudience

# The verbs a website tool logs (test_browser_commands checks they match browser_commands.LOGGED and tools.VERBS).
WebsiteVerb = Literal["open", "type", "fill", "copy", "code", "needs_you", "control", "sign_in", "download", "upload"]


@answer
class ToolIndexRowStatus(TypedDict):
    tone: Literal["ok", "wait", "fail", "run", "idle"]
    text: str


@answer
class ToolIndexRowWho(TypedDict):
    kind: Literal["bot", "person", "group"]
    id: str
    name: str
    initials: str
    members: NotRequired[int]


@answer
class ToolIndexRow(TypedDict):
    id: str
    kind: Literal[
        "api",
        "mailbox",
        "number",
        "address",
        "slack",
        "github",
        "meetings",
        "listening",
        "webhook",
        "declared",
        "website",
        "named",
    ]
    name: str
    detail: str
    way: str
    status: ToolIndexRowStatus
    who: list[ToolIndexRowWho]
    who_total: int
    needs_you: bool
    href: str
    private: NotRequired[bool]
    """An API tool whose Who can see it is Only listed"""
    service: NotRequired[str]
    """An API or website tool's service, as stored (a person may set it)"""
    vendor: NotRequired[str]
    """Who makes it (google, aws, raygun); Tools lists one row a vendor. Empty for a row that is no vendor's (a mailbox, a number, Tico's own)"""
    vendor_name: NotRequired[str]
    """The vendor, by name"""
    delivery: NotRequired[Literal["proxy", "computer"]]
    """An API tool: proxy when Tico holds its key and adds it to each call"""
    requestable: NotRequired[bool]
    """An Everyone API tool a person may not read: listed by name alone, to ask for access to it"""


@answer
class ToolIndexCounts(TypedDict):
    all: int
    needs_you: int
    api: int
    mail: int
    websites: int


@answer
class ToolIndex(TypedDict):
    rows: list[ToolIndexRow]
    counts: ToolIndexCounts
    next: str | None


@answer
class ToolVendor(TypedDict):
    vendor: str
    name: str
    rows: list[ToolIndexRow]


@answer
class ApiToolSettings(TypedDict):
    id: str
    name: str
    service: str
    base_url: str
    auth_scheme: str
    check_path: str
    delivery: Literal["proxy", "computer"]
    private: bool
    everyone_reads: bool
    """Everyone can read: every bot reads it with no grant, where Read can be held to reads"""
    record_owner: Literal["", "outside", "tico"]
    """A record integration an administrator marked (outside: the vendor owns the records; tico: Tico does): Tico reads its linked Jira issues in the background with its shared key; empty for none"""
    template: dict[str, Any] | None
    """How its several keys and settings reach the vendor (a known vendor's id, or its own): fields (variable, role: secret, id or setting) and ways (basic, headers, query); null for one key"""


@answer
class ApiToolKeys(TypedDict):
    id: str
    name: str
    preview: str
    access_level: Literal["read", "read_write"]
    expires_on: NotRequired[str | None]
    expires_source: NotRequired[str | None]
    last_used_at: NotRequired[str | None]
    can_remove: NotRequired[bool]


@answer
class ApiToolSetting(TypedDict):
    id: str
    name: str
    value: str
    updated_at: str


@answer
class ApiToolAccess(TypedDict):
    subject: str
    kind: Literal["bot", "person", "finance"]
    name: str
    initials: str
    level: Literal["read", "read_write"]
    last_used_at: str | None
    fixed: NotRequired[bool]
    """Finance reads this key; it goes when the source is disconnected, not here"""
    proxied_read: NotRequired[bool]
    """Read, held to reads by Tico's proxy: the run gets a proxy token, never the key"""


@answer
class ApiToolChecks(TypedDict):
    ok: bool
    status_code: int | None
    detail: str
    checked_at: str


@answer
class ApiToolSeenBy(TypedDict):
    subject: str
    kind: Literal["person", "group", "bot", "finance"]
    id: str
    name: str
    why: Literal["Owner", "Listed", "Can use it"]


@answer
class ApiToolMcpOnlyReads(TypedDict):
    name: str
    by: str
    at: str
    listed: bool
    active: bool


@answer
class ApiToolMcp(TypedDict):
    url: str
    transport: Literal["http", "sse"]
    auth: Literal["token", "oauth"]
    header: str
    tools: int | None
    read_only: int
    names: list[str]
    read_only_names: list[str]
    """The names its server marks readOnlyHint"""
    only_reads: list[ApiToolMcpOnlyReads]
    """Names an administrator marked Only reads, who marked each and when; listed is false once the last check no longer lists it, and active (a bot at Read may call it) is false then and stays false until it is marked again"""
    listed_at: str | None
    signed_in_by: str | None
    signed_in_at: str | None
    client: Literal["registered", "given"] | None


@answer
class ApiToolEveryoneReads(TypedDict):
    on: bool
    enforceable: bool


@answer
class ApiTool(TypedDict):
    tool: ApiToolSettings
    keys: list[ApiToolKeys]
    settings: NotRequired[list[ApiToolSetting]]
    """Non-secret values (a host, a region), each a variable every run that holds a level gets"""
    access: list[ApiToolAccess]
    checks: list[ApiToolChecks]
    recent: list[dict[str, Any]]
    status: ToolIndexRowStatus
    can_manage: bool
    private: bool
    can_set_audience: bool
    audience: NotRequired[AccessAudience | None]
    """Only to whoever may change it; null is Everyone"""
    seen_by: NotRequired[list[ApiToolSeenBy]]
    """Only to whoever may change it: who can see an Only listed tool, and why"""
    mcp: NotRequired[ApiToolMcp | None]
    """A remote MCP server (Tools > Add > MCP server): its address, how it signs in, who signed in, and the tools its last check listed; null for an API tool"""
    everyone_reads: NotRequired[ApiToolEveryoneReads]
    """Every bot reads the tool with no grant while `on` (backend/default_read.py); never where Read cannot be held to reads (`enforceable` false), whatever the switch says"""


@answer
class ApiToolActivityRows(TypedDict):
    id: str
    kind: Literal["call", "use"]
    actor: str
    result: Literal["sent", "refused", "failed", "use"]
    at: str


@answer
class ApiToolActivity(TypedDict):
    rows: list[ApiToolActivityRows]
    next: str | None


@answer
class WebsiteToolCreated(TypedDict):
    id: str


@answer
class WebsiteDeleted(TypedDict):
    deleted: bool
    id: str


@answer
class WebsiteAccountSaved(TypedDict):
    id: str


@answer
class WebsiteAccountAccessSetAccess(TypedDict):
    subject: str
    kind: Literal["person", "bot", "group"]
    id: str
    name: str
    initials: str
    members: NotRequired[int]
    via: NotRequired[list[str]]


@answer
class WebsiteAccountAccessSet(TypedDict):
    subject: str
    on: bool
    access: list[WebsiteAccountAccessSetAccess]


@answer
class WebsiteToolGroup(TypedDict):
    id: str
    name: str
    members: int
    actors: list[str]


@answer
class WebsiteCode(TypedDict):
    code: str
    expires_in: int


@answer
class WebsiteToolSettings(TypedDict):
    id: str
    name: str
    kind: Literal["website"]
    sites: list[str]
    central_only: bool


@answer
class WebsiteToolActivityRowsWho(TypedDict):
    subject: str
    kind: Literal["person", "bot"]
    id: str
    name: str
    initials: str


@answer
class WebsiteToolActivityRows(TypedDict):
    id: str
    at: str
    who: WebsiteToolActivityRowsWho
    verb: WebsiteVerb
    page: str
    account: Literal["shared", "own"]
    where: Literal["central", "own"]
    result: Literal["sent", "refused", "failed", "use"]


@answer
class WebsiteToolActivity(TypedDict):
    rows: list[WebsiteToolActivityRows]
    next: str | None


@answer
class WebsiteToolStatus(TypedDict):
    label: str
    tone: Literal["ok", "waiting", "fail", "neutral"]


@answer
class WebsiteToolAccountsSession(TypedDict):
    state: Literal["needs_you", "in_use", "unknown"]
    where: NotRequired[Literal["central", "own"] | None]
    computer: NotRequired[str | None]
    by: NotRequired[WebsiteToolActivityRowsWho | None]


@answer
class WebsiteToolAccounts(TypedDict):
    id: str
    kind: Literal["shared", "own"]
    added_by: NotRequired[str | None]
    username: NotRequired[str]
    has_password: bool
    has_totp: bool
    all_bots: bool
    holder: WebsiteToolActivityRowsWho | None
    access: list[WebsiteAccountAccessSetAccess]
    session: WebsiteToolAccountsSession
    can_use: bool
    can_manage: bool
    can_open: bool
    """The caller may open the account's live browser (the browser routes' own rule)"""
    can_remove: NotRequired[bool]


@answer
class WebsiteToolHost(TypedDict):
    runner_id: str
    label: str
    online: bool


@answer
class WebsiteTool(TypedDict):
    tool: WebsiteToolSettings
    status: WebsiteToolStatus
    accounts: list[WebsiteToolAccounts]
    host: WebsiteToolHost | None
    """The company browser host, null when none is set"""
    recent: list[WebsiteToolActivityRows]
    can_manage: bool
    private: bool
    can_set_audience: bool
    audience: NotRequired[AccessAudience | None]
    """Only to whoever may change it; null is Everyone"""
    seen_by: NotRequired[list[ApiToolSeenBy]]
    """Only to whoever may change it: who can see an Only listed tool, and why"""


@answer
class BrowserOpened(TypedDict):
    ok: bool
    where: Literal["central", "own"]


@answer
class BrowserControlState(TypedDict):
    ok: bool
    control: bool


@answer
class BrowserInputDone(TypedDict):
    ok: bool


WebsiteToolGroups = TypeAliasType("WebsiteToolGroups", list[WebsiteToolGroup])
