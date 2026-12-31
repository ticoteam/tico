# Shared credentials

How a credential reaches a bot. A bot receives only its granted Credentials; a `tools:` entry names the
variable a tool needs. The runner retrieves the granted values and resolves 1Password references. It masks a run's
granted values (as typed, URL-encoded, base64 or as JSON escapes them; a private key also line by line) with `••••`
in everything it posts and logs, also when an answer's text arrives in pieces and a value is split between them, in the
text files the run changed in the repository, and holds back a push whose commits contain one
(`runner-rs/src/redact.rs`).
Text-file scrubbing opens regular files without following symlinks and replaces them atomically in the same folder.
Oversized files are left out of publication; scrubbing never writes through a swapped file or parent symlink.

## Who can use a credential

Four words, used the same way everywhere:

- A **human** signs in. The owner and the admins are the **credential administrators**: they store, delete and grant credentials
  (`TICO_CREDENTIAL_ADMINS` names a different list). A member is never one, but stores a credential for a bot they own or manage,
  granted to that bot, and shares it with their other bots (team rule **Members store credentials for their bots**, on by default).
- A **bot** is a worker. It has the credentials it was given, and keys it made itself and stored as its own
  ([below](#a-key-a-bot-already-holds)), and nothing else. **A bot never uses a credential that was not
  granted to it**, and never another bot's: having one in its own file on its computer does not make it anyone else's.
  A bot can list the credentials granted to it (`GET /api/v2/credentials`) to check they reach its turns. Each entry has the
  credential's name, kind and variable name; it never has the value, a preview, or anyone else's grants.
- A **credential** is a stored secret with a name and, for a bot, the environment variable it arrives in (`JIRA_BASIC_AUTH`). Its value
  is encrypted and is never shown in a message, a log, an event or to a model.
- A **grant** is the explicit yes: "this credential, for this bot" (or for a person). A grant can be taken away (**revoked**) and the
  bot's next run no longer has it.

## Tico's Credentials

The **Keys** filter in Tools lists team credentials, usernames and masked previews. The owner and admins administer the vault. Each credential has its own grants. A member who stored a credential for their bot sees it listed (name, variable, grants; no **Reveal** unless it is also granted to them) and gives it to, or takes it from, bots they own or manage, while it is still theirs ([permissions.md](permissions.md#bot-owners)); giving it to someone else's bot is refused with who to ask. A granted human may reveal/copy it or attach it to bots they manage; a direct bot grant works on its assigned computer during an active run. A grant attached to a bot is stored at no more than the person's own level, and lowering theirs to Read lowers it in the same write. Revoking the parent grant removes delegated bot access. Changing a bot owner invalidates delegation from its former owner.

Credentials use AES-256-GCM with per-write random nonces and credential-bound authenticated data. Reveal operations are audited; credential values are excluded from audit and idempotency receipts. Restoring a snapshot revokes restored grants to avoid resurrecting permissions.

The Credential's variable-name field becomes an environment variable only for a granted bot, during its run (`GET /api/v2/credential-runtime`), on a Mac or Linux computer and in the Docker runner alike. File Credentials become mode-0600 temporary files during the run. A bot cannot be granted two Credentials that use one variable name (the second grant is refused until the first is taken away). Computer login entries describe existing CLI/browser sessions and must be connected separately on each computer. A bot's Tools list and Health count a granted Credential as present ("granted through the credential vault") even though its computer's secrets file does not hold it. Existing bots' own-file values migrate into grants on upgrade; an old file is never a run fallback. Storing a Credential does not erase that file or give its value to another bot.

### Proxied tools

An API tool's keys (Tools) are delivered one of two ways. **Proxy**, the default for a new tool with a known service:
the key never leaves the server. In its place the run gets a proxy token in the key's variable and the proxy's address
in `TICO_TOOL_<ID>_URL`; it calls `$TICO_TOOL_<ID>_URL/<path>` with the token where the key goes (or `tico tool call`),
and `/api/v2/tool-proxy/<id>/<path>` checks the token, picks the key by the caller's level (a Read caller gets the read
key; with no read key it may only make GET, HEAD and OPTIONS calls, and POSTs that are MCP calls which only read: the
session's set-up, listings, and `tools/call` of a tool the server's own `tools/list` marks `readOnlyHint`), sends the call on with the vendor's auth, scrubs
the key out of the answer and logs one row (path and query keys, never values or bodies) on the tool's Activity. A write
meets the org rules before the key goes in (docs/dev/rules-plan.md, Links): one that breaks a Block or an Escalate rule is
refused (403 `rule_blocked`, naming the rules) and nothing is sent. Twilio and Close SMS
sends on record integrations must go through [Outbound actions](outbound-actions.md#sms). A token
is signed by the server, names one tool and one bot, and works only while the run it was made for is leased or running
(a watcher's while its bot is assigned to that computer, for at most 12 hours); taking the level away stops the next
call. A run's token stays with its runner (runner-rs/src/tool_relay.rs): the key's variable holds a stand-in, the same
for every run of the bot's conversation, and `TICO_TOOL_<ID>_URL` names the runner's relay on 127.0.0.1, which puts the
running attempt's token in the stand-in's place and passes the call to the proxy. Between runs the stand-in opens
nothing, so a harness kept for the conversation's next message holds no live token and is started the same way. The proxy sends only to a public https address: it resolves the tool's name at each call, refuses it when any
address it resolves to is not public (a cell's metadata service, this machine, a private network), and connects to the
address it checked, keeping the name for Host and TLS (backend/egress.py). **Computer** is the older way, and what every tool stored before Tools had: the value goes to the run's
environment as above, so whoever controls that computer can read it. Tools lists those under Needs you with
"Move to proxy". `tico tool call` is only for tools Tico proxies: a tool whose key is in your environment, you call
directly. Called for one anyway, it says the access is on this computer and names the variables it found by the tool's id
(`JIRA_*`, or the first word's: `CLOSE_*` for close-crm), names only, never values; with none, it says to check the
grant (clients/tool_call.py `not_proxied`). The MCP tool `tico_tool_call` runs in a server a harness starts with
Tico's own variables only, so it cannot see a key in the agent's shell: with none of its own it says how to look
(a Python line that prints the `JIRA_` names, never values) and what to do either way. One exception holds a bot at Read to reads on a computer tool too: a bot granted Read gets the tool's
read key when there is one, else (only a Read and write key) a proxy token as for a proxied tool, so its calls go through
the proxy's Read rules; a tool with no API address cannot be held to reads, and Who may use it marks that bot's row.

**Write keys of ads, payments and CRM tools live in the proxy** (Meta Ads, Stripe, Brex, Mercury, Close, HubSpot,
Pipedrive, Attio: `tool_services.GATED`, known by a vendor's id, an explicit alias or its API's exact host, never a
display name). This policy comes first in the one delivery decision (`credentials.held_at_read`, which the runtime, a
reveal, default reads, Rules › Links and the report follow): before the tool's own delivery and before the check that
hands an id as its value. Reading by default never hands out such a write key (Google Ads reads by default only with a
real Read key, and a bot held at Read never gets nor reveals its write key). On such a tool, and on a tool a change
would make one, its keys (value, level, end date, removal, a key moved on or off it from the Tools chat), service,
address and delivery change only by a person signed in themselves, never an agent, with a person's rights or not,
confirmed or not, nor a person's token in a script. A key stored or brought
from a computer under such a vendor's variable stays a key on a tool with the vendor's address, never an id's
addressless tool nor a setting, and no one-time move makes it one. A service given at create is kept as given. Every Read and write grant on
one of them reaches the run as a proxy token, even where the tool's keys go to computers, so every write meets the
Rules gate and shows on Rules › Links; no agent reveals such a key (a bot, or the Assistant or Agent Ops with a person's
rights): only a person signed in themselves does. Google Ads, whose calls are signed on the computer, and a tool the
proxy cannot call keep their keys, and are Not covered. A run that had a key before may still hold it:
`python -m backend.proxy_keys <database>` lists, read only, the bots' grants on these tools (`proxied`: to rotate at the
vendor; `direct`: still as they are; `unknown`: where only the key's value would say) and the computers whose runner
predates proxy tokens. Nothing is revoked or
rotated. A vendor's search or query POST (HubSpot, Attio, Close, Google Ads), at the vendor's own API host only, is a
read, not a write.

**Status.** A tool's check is one authenticated GET to its check path (its known service's when it has none, at that
service's own address) with each stored key, every 30 minutes for every tool with an address and a check path, its keys
on the proxy or on computers alike (the server holds every value, and a check sends a key only to the tool's own public
https address). A 2xx is **Working**; a 403 is **Works (limited)**, not a problem: the vendor knows the key and the
path needs a scope the key was not given (a restricted ElevenLabs or Calendly key). So is a 401 whose reply says a
permission is missing (`missing_permissions`, `insufficient_scope`, read from the WWW-Authenticate challenge and the
first 2 KB of the reply, nothing kept). Any other 401 is **Key rejected** (and the 403 a known service answers a bad key
with: Vercel's); anything else is **Check failed**. A proxied tool's real calls outrank its check: any 2xx in the last
24 hours makes it Working whatever the check said, until a check that used to pass has failed twice in a row since
that call: the tool stopped, and reads as its check does. Only 3 calls in a row answered 401, with no 2xx since, make it
Key rejected. The proxy reads a real call's 401 the same way and records only that it named a missing permission (never
the reply's text), so calls a restricted key may not make never count toward Key rejected, and the newest such call
ends the count as a 2xx would. A status counts only the checks that would run today: an id stored as a key is never checked, and a tool
with no address or check path reads from its real calls alone, so an old check row never keeps it Key rejected.

**Reconnect tasks.** A tool that turns Key rejected (its check, or its proxied calls; never Works (limited)) gives the
Tools page's owner (the Tools Owner, else Agent Ops) one task, **Reconnect <vendor>**, whose thread holds a key card for
the person who connected the tool, or a credential administrator when they may not change it. A run whose failed command
got a 401 with a key no check reaches (a tool with no check path) opens it too. The value typed into the card replaces
that key in place, every grant kept. A repeat adds nothing to the open task and tells nobody; the task closes itself
when the tool reads Working again or the key gets a new value (the card, Tools or the API), and closes as not needed
when the tool is deleted (backend/reconnect_tasks.py).

**End dates.** A key's end date shows on its Keys card. GitHub and Cloudflare say it themselves: each check that works
reads it (GitHub's `GitHub-Authentication-Token-Expiration` header, Cloudflare's token verify `expires_on`), and the
card shows it "from GitHub" with no Set, since the vendor's date replaces a typed one. For any other vendor a person
types it with Set. From 14 days before it the tool reads **Expires in N days** under Needs you, and the Tools page's
owner gets one task, **Renew <vendor> key**, with the same key card as a Reconnect task and the bots that hold the key
named. It is looked at after each check and every hour, so a key no check reaches is renewed too. It closes itself when
the key gets a new value or its date moves more than 14 days away; a key that lapses first keeps the same task.

**Ids are not keys.** A variable whose name says id (`_PROJECT_ID`, `_ACCOUNT_ID`, `_ACCOUNT_SID`, `_ORG_ID`,
`_WORKSPACE_ID`, `_TEAM_ID`, `_CUSTOMER_ID`) and whose value is one short word that does not look like a credential is a
setting, never behind the proxy: a bot sends it as it is (Twilio's Account SID is also its Basic username), so a proxy
token in its place breaks the bot. A name with KEY, SECRET, TOKEN, PASSWORD or CLIENT as a word stays a key
(`AWS_ACCESS_KEY_ID`, `GOOGLE_ADS_CLIENT_ID`). An id stored as a key goes on a computer tool of its own with no address,
a proxied tool's id key reaches runs as its value, a check never sends one, and a one-time repair moved the ids stored
behind the proxy before this rule into settings on a tool their holders hold (else onto a computer tool).

**Everyone can read.** Every bot reads every company tool at Read with no grant, exactly as a grant at Read reaches a
run (its key or proxy token, its settings, its MCP server), while the tool's switch on the **Everyone** row of Who can
use it is on: on for every tool by default, a credential administrator turns it off (event `tool.everyone_reads_changed`).
Only where Read can be held to reads: the tool has a stored Read key, or the proxy can call it. A tool with only a Read
and write key on computers and no API address (a database URL, an SSH key, a file) never reads by default, and has no
Everyone row; nor does an Only listed tool, a website login, or the Tools page's owner. Nor is an OpenRouter key on computers
ever given this way: it pays for a bot's model, so only the bots granted it get it. An explicit grant always wins:
a bot granted the tool uses that grant, and a variable an explicit grant gives is never given again by default. A
variable several such tools would give (two PostHog projects) is given by none of them: the bot's Tools tab lists it
as several to choose from until a person grants one. The bot's Tools tab marks a tool it reads this way
(backend/default_read.py).

A remote MCP server a bot declares in bot.yaml whose key Tico holds (a proxied tool, or Read as above) is reached
through the proxy too: the runner sends it to `$TICO_TOOL_<ID>_URL` plus the server's path under the tool's API address,
with the run's proxy token in its header, and the proxy puts the key in its place. A server whose address is not under
the tool's API address is not passed, and the turn's diagnostics say which address to set.

### Auth templates

A vendor account made of several values is one tool, never one tool per value. Its **auth template**
(`tools.auth_template`, backend/tool_templates.py) lists the account's fields, each a variable: a **secret** (a key on
the tool), an **id** (sent as it is: a setting, or a key whose value runs get as it is) or a **setting** (a host, a
region, a profile). Six vendors have one built in (backend/tool_services.py `TEMPLATES`, from each vendor's docs):
Twilio (Account SID and Auth Token, or API key SID and secret, as Basic), Google Ads (developer token, client id and
secret, refresh token, login and customer ids), AWS (key pair, session token, region, profile), PostHog (personal key,
host, project id), ElevenLabs (`xi-api-key`) and Calendly (Bearer). A variable is a field by its name: the vendor's
prefix, an account label, the field (`POSTHOG_CRO_API_KEY` is PostHog's CRO account's key). Another vendor's tool takes a
template of its own (`PUT /api/v2/api-tools/<id>/template`: `{fields: [{id, env, role}], ways: [...]}`).

A tool with a template holds one key per variable per level. A level grants each variable's key for it, the default
read reads each, and every field the bot holds reaches its run as its own variable: a secret as a proxy token (proxy)
or its value (computer), an id or setting as its value. Through the proxy the template's **ways** build the vendor's
auth from every field the caller holds, the first way whose fields are all there: `basic` (two fields as user and
password), `headers` (a header pair, or one), `query` (with headers: query + header). The caller's token may sit in any
of those places; the proxy drops what the caller sent there and sends the template's values, and scrubs each from the
answer. A template with no ways signs on the computer (AWS SigV4; Google Ads, whose OAuth refresh stays with the client
library on the computer for now), so its keys go to computers together. A check sends the Read and write keys together
by the first way they fill, as one row.

**Paste.** Library > Apps > Add tool > API's Keys box and Keys > Paste on a tool take every value at once (lines `NAME=value`,
`NAME: value`, or bare values). `POST /api/v2/tool-templates/classify` names each as a known template's field by its
name or its shape (an `AC…` value is Twilio's Account SID) or, for any other vendor, marks it secret, id or setting by
the rules above, and answers no secret's value; `POST /api/v2/api-tools/<id>/paste` stores the same text in one click:
secrets as Read and write keys under their variables, ids and settings as Settings, and the template. In the Tools
chat's key drop, a secret no rule names for its vendor takes the variable of the one known template its shape fits.

**Grouping.** Once, at start, the tools that are one vendor account's values (each tool's every key and setting a field
of one known template under one label) became one tool named vendor and label ("Twilio", "PostHog · CRO"); a tool named
after its variable got vendor and label too ("Slack · Sentry bot"). Nothing a bot reads changed: each grouping ran
between two reads of every bot's run environment and was rolled back if any variable would change or go. A key's
proxy address variable keeps its old tool's name (`credentials.former_tool_id`), and the proxy answers the old address.
Whoever held one of the parts explicitly holds every variable of the account at their level (the union of grants); what
anyone gained is in the event `tool.grouped`. A sensitive vendor (AWS) or an Only listed tool whose grouping would give
anyone a new value was left apart and asked of the Tools Owner as a task; a vendor whose variable two tools hold (two
accounts, or copies) was left apart. A credential administrator splits a grouping back (Keys > Split, `POST
/api/v2/api-tools/<id>/ungroup`): its parts come back with their keys, settings and names, and the grants it made are
taken back; calls and checks stay on the tool that held them. A USERNAME and PASSWORD stored as two keys
(`VPM_TIDY_USERNAME`, `VPM_TIDY_PASSWORD`) is a sign-in: the Tools Owner gets one task each to offer it as a website
account; both variables keep reaching runs until it confirms no bot reads them.

### MCP servers

**Library > Apps > Add tool > MCP server** connects a remote MCP server (streamable HTTP) by its address. Tico asks the server first,
from the server and under the proxy's address rules: an `initialize` with no sign-in. A 401 or 403 means it needs one:
a pasted token always works, and when the server names an OAuth authorization server (`WWW-Authenticate: Bearer
resource_metadata=…`, RFC 9728, or `/.well-known/oauth-protected-resource`) **Sign in** is offered too.

- **Paste a token**: a personal access token or API key, stored as the tool's key. It goes as
  `Authorization: Bearer <token>`, or as the whole value of another header you name (an `X-Api-Key`, say). Raygun's
  server (`https://api.raygun.com/v3/mcp`) takes a Raygun personal access token as the Bearer.
- **Sign in**: OAuth's authorization code with PKCE. Tico registers itself with the server's authorization server
  (dynamic client registration, RFC 7591) when it offers that; otherwise the person adding the tool gives a client id
  (and secret) made there for Tico, with the redirect address `<your Tico address>/api/v2/tool-oauth/callback`. The
  sign-in belongs to the company, and the tool shows who signed in. Its access and refresh tokens are sealed like any
  credential, refreshed by the server alone, never revealed, and never sent to a computer: a signed-in tool is always
  on the proxy. When the server refuses a refresh the tool says **Sign in again** under Needs you, and a bot's calls
  are refused with the same words.

The tool's check is `initialize` and `tools/list` instead of a GET: Working or Key rejected as any tool's, and the
number of tools the server lists, with how many it marks read-only (`readOnlyHint`).

#### Only reads

A bot at Read on an MCP tool with a Read and write key or a sign-in may call only the server's tools that only read:
those the server's own `tools/list` marks `readOnlyHint`, and those a credential administrator marked **Only reads**.
The proxy saves vendor hints from connection checks and listings at the registered MCP address. These hints survive
a restart. A listing page or a check that reaches its inventory limit updates hints for the tools it sees, including
those beyond the display limit.
A complete check or a listing returned in a single page can also withdraw hints for tools that are no longer listed.
Many servers leave the hint off their reads, and the MCP specification treats hints from a server as untrusted, so the
decision is the administrator's. Tap the tool count on the tool's page: **What it can do** lists every tool the last
check found, with **Read-only (vendor)** on hinted ones and an **Only reads** switch on the rest (others see who marked
it). Each switch sends only its own name (`only_reads_on` / `only_reads_off`), so a page loaded before another
administrator's change never undoes it; from the command line `tico tool edit <tool> --only-reads-on a,b` and
`--only-reads-off a,b` do the same, `--only-reads a,b` sets the whole list (a suspended mark it keeps stays suspended),
and `tico tool show <tool>` lists the marks with who made them and which are suspended. Only a name the last check listed can be marked (a
name over 200 characters is left out of the listing, never cut short; a 200-character name from a listing made before
names were kept whole waits for a fresh check); a hinted name is already a read. A marked name a check finds the server
has dropped is suspended: it stays with who made it, shown **no longer listed, not used**, and grants nothing, even if
the server lists the name again, until an administrator marks that name afresh (the switch, or `only_reads_on`). A renamed tool needs a new mark. Each change is a `tool.only_reads_changed` event with what was added
and removed, shown in the tool's activity with who made it. The proxy reads the marks from the tool on every call, so they hold across a restart; for the Rules gate a
marked tool is a read only at the tool's exact MCP address, as a hinted one is. A bot at Read refused on an unmarked
tool is told an administrator can mark it Only reads, or set Read and write. Mark only a tool you know only reads:
every Read bot on the tool can call it.

An MCP tool is granted by level like any tool, and a bot needs **no bot.yaml entry** for it: each run's
`credential-runtime` lists the server of every MCP tool it holds (`mcp_servers`: name, address, transport and a header
with the key's variable as `${VAR}`), and the runner passes it to the harness beside bot.yaml's own servers (bot.yaml's
wins when both use a name). On the proxy the address is the tool's proxy address and the variable holds the run's
proxy token; the proxy puts the stored token, or the sign-in's current access token, in its place. On computers (a
pasted token only) the address is the server's own and the variable holds the token. Older SSE servers are not added
this way: they stay a bot.yaml `tools:` entry.

Model credentials named `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` or `CURSOR_API_KEY` infer
that variable when the optional variable field is blank. An explicit variable always wins. Older name-only model
credentials gain the variable when they are granted, without changing the secret. A key that signs computers' models in
is added in **Settings > Providers** and given to computers with the CLI ([Computers](computers.md#api-keys-on-a-computer)); a grant
here to every computer is refused with that address. A key there gives no bot access: grant a bot separately.

## Website logins

A **website tool** (Library > Apps > Add tool > Website) is a site the company signs in to: its sites (a host such as
`app.example.com`; its subdomains count; plain `http://` only when written so) and its accounts. Each account is a
login Credential: a username, a password and, optionally, a **2FA key** (the setup key or `otpauth://` link the site
shows when 2FA is turned on). The password and the 2FA key are sealed like every other value. The username and the
password may be left blank for a site a person signs in to by hand (Google or SSO sign-in, an emailed code, a
passkey): a bot's fill or copy of the missing value is refused with `no_password` (or `no_username`), and the bot asks a
person to sign in through the live view; **Replace login** adds a password later.

- **Shared** account: used by the people, bots and groups it is shared with (**Who may use it**, the same grants as any
  Credential). Credential administrators add one. A new shared account is used by nobody until you choose in **Who can
  use it**: **All bots** reaches every bot, including bots added later. People always need their own grant (or a group).
  Existing accounts keep their saved access. All bots is a website-account grant, not permission to reveal a password
  or to give an API key to every bot. A group gives it to every person and bot in it and in the groups nested under it,
  now and later, as a group in **Who can see it** does; leaving the group, removing the group from the account or
  deleting the group ends it at the next use. Only a credential administrator changes All bots or shares with a group,
  and only on a website login: never an API key.
- **Own** account: one person's or one bot's, used by them alone (and by that person's Assistant). It is never shared.
  A person adds one for themselves or for a bot they manage.
- Which account a caller gets on a site: their own there, else the shared one shared with them (the oldest when there
  are two), else "No account".
- **Central only** (for banks): the site runs only in the browser host's browser (see
  [Computers](computers.md#browser-host)), and its login is never copied to a clipboard or shown as a code.

What leaves the vault, and to whom:

- The password goes only to the computer whose browser types it, inside one `tico login fill` (or onto the caller's
  own clipboard for 30 s with `tico login copy`). The computer types it only on the tool's own sites over https, and
  only into a password box. It is masked in every run's output on that computer.
- The 2FA key never leaves the server. The server works out the current code when a fill, copy or code is asked for and
  sends only the 6 to 8 digits. At most 100 successful fills, copies and codes an hour per account; a refused fill does not count.
- A bot never sees a password or a 2FA key: no environment variable, no file, no list, no event. Login Credentials
  never go to `credential-runtime` or a computer's secrets.
- A person who can use the account sees the current code (**Show code**) and may reveal the password (**Reveal
  password**, logged). A bot, an agent token, Agent Ops and the Assistant cannot reveal it.
- Every open, fill, copy, code, download, upload and ask is a row on the tool's Activity: who, the page (no query
  string), own or central. Never a value.

How a bot uses one is [integrations/website.md](../integrations/website.md); the commands are in
[the CLI](cli.md#websites-tico-browser-and-tico-login).

## The key: nothing to set up

During a server-first upgrade, every Computer is offered the one-time import of legacy team `HUB_`
variables. No runner version is needed. Existing grants keep working. A Computer that is offline
has not run the import yet, and it runs when it next connects.

The vault works as soon as Tico starts. The AES-256 data key is 32 random bytes made once, the first time a credential is stored,
and kept in `credential.key` (mode 0600, the server's user) in the data volume next to the database (`/data/credential.key` in the
Docker install). The database holds only encrypted values and a fingerprint of the key, so a copy of the database alone cannot read them.
The key is never logged or returned by any route.

**Automatic backups include `credential.key`** in the same destination as the database: the backup loop copies the file
that Litestream does not copy. Anyone who can read both can decrypt vault credentials, so protect the complete backup as a secret.
See [The local credential key and backups](#the-local-credential-key-and-backups). An additional copy in a password manager can help
recovery; separate key storage requires your own backup and restore process. A database restored without its key file cannot decrypt any credential: Credentials
says the key file is missing, and Tico never makes a new key over an existing vault, so nothing is lost by putting the file back.
Re-enter the credentials only if the key is truly gone.

To use AWS KMS instead, set `TICO_CREDENTIAL_KMS_KEY` (a key id or alias). Then the data key is wrapped by that KMS key and only the wrapped form
is in the database. Setting it on a server that has been using the key file wraps the same key with KMS on the next use, without
re-encrypting anything, and the file can then be deleted. An install that began with KMS is unchanged, and taking the KMS key away
again is refused rather than starting a second key.

In Docker, set the KMS key in the install's `.env` and run `docker compose up -d` to recreate the server.
The server container also needs AWS credentials and a region, with `kms:GenerateDataKey`, `kms:Encrypt` and `kms:Decrypt`
on that key. An instance role can provide the credentials. For an AWS credentials file, mount it read-only and set the SDK's
region in `compose.override.yaml` (keep the file private and outside version control):

```yaml
services:
  server:
    environment:
      AWS_DEFAULT_REGION: us-east-1
      AWS_SHARED_CREDENTIALS_FILE: /run/aws/credentials
    volumes:
      - ./aws-credentials:/run/aws/credentials:ro
```

**Settings > Status > Health > Details** shows a **Credential encryption** check that reports whether the data key is wrapped with the requested KMS key.
Before the first credential save, or until a local key is wrapped on its next use, it warns that KMS is not active yet.
If saving fails, check the container's AWS credentials, region and key permissions; existing encrypted values stay intact.

## Store a new Credential

From your own shell ([profiles](cli.md#which-company-profiles)), with the value in a file only you can read:

```sh
tico credential add 'Linear (Ops)' --env LINEAR_API_KEY --from-file ./linear.key --kind api_key
tico credential grant LINEAR_API_KEY --to <bot>
```

`--env` is the exact variable its Tool needs, and `--kind` is `api_key`, `token`, `password` or `connection`.
Storing alone does not grant it; `--for-bot <bot>` on the first command does both. A key for an API or MCP tool goes in
as you add that tool, in **Library > Apps > Add tool**.
Agent Ops can instead request a Credential card in a thread and store and grant it with your rights; the Tools Owner
opens the same card for the bot that needs it, and you save it.
Use file import only to migrate a value already in an older install; never set up a new bot by
writing `secrets/<bot>.env` or `_shared.env`.

## Give a bot a credential another bot has

Say it in the DM with Agent Ops: "Give Engineering Monitor the Jira access Jira Manager has." Agent Ops acts as you. A credential administrator may grant it; the person who stored it may give it to a bot they own or manage; a holder may delegate a stored credential to a bot they own or run.
Importing from another bot's file still needs a credential administrator. File import is only for migration of an existing value. It runs at once, with no Confirm card,
and then tries the connection as the bot:

1. If the credential is only in the first bot's own file (`secrets/<bot>.env` on its computer), Agent Ops moves it into Credentials first
   (`tico credential import JIRA_BASIC_AUTH --from-bot jira-manager`). The computer that runs that bot reads the variable from
   that one file and sends it to the server itself, over its own signed-in channel. The value is not printed, logged or put in a
   message, and the file is not changed, so the first bot keeps working. Only a credential administrator can ask, and only for a
   variable in that bot's own file (not `_shared.env`, not another bot's).
2. It grants the stored credential to the second bot: `tico credential grant "JIRA_BASIC_AUTH" --to engineering-monitor`. (`--to` takes the
   bot's name or slug; the credential is named by its name or its variable.) The second bot has it, as that variable, from its next run.
3. To take it away: `tico credential revoke "JIRA_BASIC_AUTH" --from engineering-monitor`.

The same three steps are the tools `tico_credential_import`, `tico_credential_grant` and `tico_credential_revoke`, and a key opened under the Keys filter in Tools
does the grant and revoke by hand. A grant to a person still asks for the person's own click when it comes through Agent Ops.

## The local credential key and backups

Without `TICO_CREDENTIAL_KMS_KEY`, the data key is 32 random bytes in `/data/credential.key` (mode 0600) on the server's data
volume. The database holds ciphertext only, so **a database restored without that file cannot decrypt a credential**. Litestream
copies the database and not the file, so the backup loop copies the key to the same backup destination: the bucket and prefix in
`TICO_BACKUP_URL` (object `credential-key/credential.key`), else the `tico-backups` volume. It copies it when the key first
appears and whenever it changes, and never logs it or sends it anywhere else. The object is encrypted at rest as the bucket is;
because the database backup is in the same bucket, keep it private, limit its access key to it, and turn on versioning.

Health shows **Backups** as a warning while a local key exists, backups are set up, and the key has not been copied yet; with
backups only on this server the note says the key is lost with the server too.

To restore: `docker compose run --rm --no-deps server restore` brings back the database, attachments and the key (see
[Backups and restore](install.md#backups-and-restore)). By hand, copy `credential-key/credential.key` from the backup
location to `/data/credential.key` (32 bytes, mode 0600, owned by the server's user) before the server starts. Tico never makes a
new key over an existing vault, so putting the file back loses nothing. Setting `TICO_CREDENTIAL_KMS_KEY` replaces the file
as the thing to protect: the data key is then wrapped by KMS in the database.

One more key file sits beside it and is copied and restored the same way: `github-app.key` (the GitHub App's private key,
client secret and webhook secret, and the directory sync credentials). It is not the vault's key, so a restore needs both
([Backups and restore](install.md#backups-and-restore)). The Slack tokens are vault rows of kind `service`, never listed,
granted or revealed; an older install's `slack.key` is read once, on the first start, to move them into the vault ([Backups and restore](install.md#backups-and-restore)). Health's **Stored
secrets** check names any secret this server cannot open and the file to put back. Hand-run (`python -m
backend.manage backup`) and scheduled bundle backups carry both as well.

With `TICO_CREDENTIAL_KMS_KEY` set, new GitHub App and directory sync secrets are sealed with the vault's
KMS-wrapped key. One sealed with `github-app.key` before KMS was set still opens with that file, and is
re-sealed with the vault's key the first time it is read; until then Health's **Stored secrets** says how many still
need each file. Reading never makes a key file.

## Other secrets the vault seals

**Support ticket secrets.** Tico HQ answers a support request with a secret for that ticket alone; the server keeps it
sealed with the vault's data key (`support_tickets.hq_secret`, AES-256-GCM, bound to the ticket), never in plaintext.
On a fresh install the first ticket makes the vault's key, as the first credential would (`credential.key`, or the KMS
data key): it is then backed up like any key. When the vault cannot be opened (`credential.key` missing, KMS
unreachable), filing a ticket is refused with `vault_unavailable` before anything is sent to HQ, so no ticket is made
that this server could not keep. Secrets an older release kept in plaintext are sealed when the server starts; that is
idempotent, and when the vault cannot be opened at start they are sealed on the next start or the next use.

**Company model subscriptions.** A Claude setup-token, ChatGPT login or model API key an owner or admin saves in
Settings > Providers ([Computers](computers.md#company-subscriptions)) is sealed the same way (`model_subscriptions.sealed_at`,
bound to the subscription), saved through the vault's keyed request fingerprint, and never returned by a list. **Connect**
gets the same value from a sign-in on a computer, which sends it once in its own request, outside the sign-in relay and
any request receipt; the browser never holds it. Bots, the
Assistant or Agent Ops acting for a person, and support sessions cannot save one. The hub records the turn's payer in
`attempt_subscriptions` and sends its value with the claim, as the turn's own credential; a runner without per-turn
credentials is asked to update instead.

**A pairing's agent credential is not in the vault.** From approval until the Hermes or OpenClaw profile collects it, the
minted credential waits in `agent_pairings.token` sealed to a public key derived from the pairing secret, which only the
profile holds (X25519, HKDF-SHA256, AES-256-GCM). The server keeps the secret's hash and that public key, so neither the
database nor the server can open it without the profile's next poll. It is wiped at the first heartbeat, or when the
pairing expires.

## Credentials asked for in the chat

A bot that needs a credential opens a **credential card** in the thread where it asked (`tico credential request <VARIABLE> --for-bot <bot> --label
"your Jira credential" --format "you@example.com:API token" --help-url https://...`): the title says what it is for, the input shows the exact format,
"Get one" opens the page where the token is made, and Save sends the value from the browser to `POST /api/v2/credential-requests/{id}/save`.
The server checks its shape (a `:` where the format has one; never echoing the value), stores it in this vault under the variable's name
(a credential already holding that name for that bot is replaced, one shared with other bots is left alone), grants it to that one bot, and wakes the
asking bot with "Saved". The value is in no message, event, receipt or log, and never reaches the model. Only the human who was asked, or a
credential admin, can fill a card. A credential admin stores any; a member stores one for a bot they own or manage, replacing only a
credential they stored themselves, unless the owner turns **Members store credentials for their bots** off in Settings > People; anyone
else sees who to ask.

A bot asking from a task (its turn works on one) puts the card in the task's thread instead, for the person who wrote to it
there, else the first of its operator and the company owner who can read the task (none: the ask is refused), and the
task is Paused on the card until it is saved (the person sees it in [Needs you](tasks.md#needs-you)). Anyone who
manages the bot and can read the task may also open and save that card, and it is in their Needs you too, so the task
never waits on one person; only the person asked, or a credential admin, cancels it. Saving it, by whoever, takes it out
of every Needs you and wakes the task once with "<label> is saved. Continue." in place of the "Saved" message. Agent Ops asking on its own
task does the same, for the person it acts for. A bot asks for its own credential; Agent Ops and the Tools page's owner (the
Tools Owner) may ask for any bot's (`--for-bot`), the Tools owner never for itself: it holds none of the keys it connects. Asking again on the same task returns the open card; another task's open
card for the same variable stays (saving either saves both); canceling the card ends the pause and tells the bot.
When the task finishes, changes hands, or is made private from the card's person, its card says Not needed and its
request is canceled; a person who cannot read the task cannot open its request either.

## A key a bot already holds

A bot that made a key itself (through a vendor's API, or one already in a file on its computer) keeps it as its own,
with no person and no page: `tico credential add <name> --from-env <VAR>` or `--from-file <path>` (MCP
`tico_credential_add`; the value is read on that computer and is never an argument). It is stored under `--env` (by
default the `--from-env` name), granted to that bot alone, and reaches its next run like any granted key. It goes on a
new tool of its own under the vendor of `--tool` (or of its variable and name), its key on computers and **Everyone can
read** off, so the tool others use and its keys are never changed and no other bot reads with it. Storing again replaces
only a key the bot stored itself; a bot never overwrites anyone else's key, never gives its own to anyone else (a
credential administrator does that in Tools, where the key shows like any other), and a variable it already gets from
another key is refused (one value per variable). The run is scrubbed of the value, and the audit log records
`credential.created`, `credential.granted` and `credential.set_for_bot` as the bot, never the value. The Tools Owner keeps
no key of its own. The rule is `_itself` in `backend/tool_access.py`.

If a human pastes a credential into a thread instead, Agent Ops stores it with `tico credential set <VARIABLE> --for-bot <bot>` (the value on standard input,
never on the command line) as that human, and the server takes the pasted words out of their messages, the run's recorded events and the answers kept
for retries, replacing them with `•••• saved as <VARIABLE>`; later events of the same run are scrubbed as they arrive. The runner masks granted values in
what it posts and logs. `tico message redact <id>` does the same for one message.

## Access asked for on a tool or a repository

A bot that needs a level on something that exists (a tool in Tools, a GitHub repository) asks for it with
`tico access request <tool or owner/repo> --level read|read_write --why "..."` (MCP `tico_access_request`; Agent Ops, the
Tools Owner and people name the bot with `--for`). It never files a task for it.
- It already has that level (a grant, Everyone can read, a repository it reaches): the answer says so.
- Read on a tool every bot could read by default (a Read key, or the proxy's read filter, and Everyone can read on), or on
  a repository the team ticked that is no bot's own, is granted at once. The person who added the tool or the
  repository gets a card saying so, with Take back.
- Anything else (a write, a tool switched off, an Only listed tool, a database or a key on computers, a bot's
  repository) is one card for each of the bot's own owners who can see it through (grant it and read the task that
  asked); when none of them can, for each person who can grant it, the one who added it first, in their chat with
  the Tools page's owner. The first Grant or Decline decides; the other copies show it and ask nothing.
- Asking again adds nothing and notifies nobody, except from a task nobody asked can read: then each person who can
  grant it and read that task (and the task that first asked, if any) gets a card too, and the task waits on theirs.
  One open request per bot, resource and level.
- A request closes itself the moment the access exists, whoever gives it and however: the card, Tools, the Tools
  Owner, the API, Everyone can read turning on, Settings > General > Repositories. The task it was asked on waits on it
  (Paused) and is woken once, with "granted" or "declined"; deleting the tool closes it at once and wakes the task
  with "the tool was removed". An hourly pass closes what no write announced, and old
  free-text access tasks whose title names one bot, one level and resources that exist, once that access exists.
- `tico access stats` gives the week's numbers: requests, how many reached people, the share granted at once and the
  median time to grant. The Tools Owner's weekly review reads them.

## Keys dropped in the Tools chat

The Tools chat is a person's chat with the Tools page's owner (the built-in Tools Owner by default, else an IT Support
Specialist the company hired; Settings > General > Page owners). In a company with neither, the General Manager stands
in, and the chat with it stays an ordinary chat: no key guard and no key cards. In the Tools chat's composer, and no
other, a paste, dropped text or typed words are scanned in the browser before they reach the text box, with the
credential formats in `backend/secret_rules.json`, including vendor key prefixes, PEM private key
blocks, JWTs and passwords in URLs. Each match becomes a locked item showing its kind, a variable name you can change and a
preview (first 3 and last 3 of a key, dots for a password); the words go in as text and nothing is kept as a draft. On
Send each value goes straight to this vault (`POST /api/v2/credentials`, source `tools-chat`), and only then does the
message go, with `[saved NAME]` in each value's place: the bot reads names, never values. Only a credential admin can
send keys there; a name already in the vault waits for Replace or a new name.

The server runs the same rules on every message a person puts into that conversation, from any client, and refuses one
that still holds a key before it is stored or reaches a model ("This looks like a key. Save it instead?"). The owner
then proposes which tool, level and bots each key is for with `tico_tools_propose_grant`; the server builds the card's
rows itself (never the owner, every bot or every computer), and only your Grant attaches each key to its tool and grants
the bots. The tool's check runs on the server and the card says Connected or Didn't work, with Paste a new key.

## Credential files on the computer

Bots receive only their granted Credentials. A run does not inherit the runner's process credentials, `_shared.env`,
its old bot file, or a profile file. Revoking a grant takes the value out of the next run, even when an old file still has it.

On upgrade, each existing bot automatically gets grants for everything it could read before: its own file's variables,
every key in its computer's `_shared.env` (except the Codex sign-in key), the variables its Tools name, and the key used
by its model runtime. The Computer encrypts those values into Credentials through its own signed-in
channel. A bot created after the upgrade inherits no shared tool credentials. Migration is once per existing bot, and
never restores a revoked grant. A pending one-time migration stays pending until the Computer runs it. An offline
Computer runs it when it reconnects. The `HUB_` pass needs no particular runner version. Computers older than 0.6
are not supported. Legacy files stay available to operator tools, but are no longer a source for run environments.
A variable that is a setting rather than a key, a name ending in `_HOST`, `_REGION`, `_PROFILE`, `_PROJECT_ID`,
`_BUCKET` or `_URL` whose value does not look like a credential (one line, no key shape, no user, password or token in a
URL), comes in as a **Setting** on the tool of its vendor the bot holds a key of (`POSTHOG_HOST` beside `POSTHOG_API_KEY`
on PostHog), so every run that can use that tool gets it in the clear. With no such tool, or one that already has
another value under that name, it comes in as a key, as before. Keys stored before Settings existed move the same way
once, at the server's start, and only where every bot or person holding the key still gets the variable from the tool;
the key goes after its setting is there (backend/tool_settings.py).
On isolated Computers, the supervisor owns these files. A Computer without process isolation still has the shared
filesystem trust boundary described in [SECURITY.md](../SECURITY.md); environment filtering does not isolate its shell.
Use Credentials or its thread card for new values; grant them to the bot that needs them.

## 1Password references

A stored Credential may be `op://vault/item/field` instead of the credential. The runner
resolves it at run start with a read-only 1Password service account (`OP_SERVICE_ACCOUNT_TOKEN`
on the Computer, `runner-rs/src/op.rs`). The service account token stays with the runner; only the resolved granted value reaches the bot. A reference that does not resolve becomes an
empty value, so preflight shows it as missing instead of a run failing halfway. Rotating an item
in 1Password reaches a reference on the next run.

`scripts/vault-sync.sh` is the by-hand complement: it copies plain values from 1Password into
legacy credential files for migration or service jobs outside bot runs. It does not grant a bot access;
store new bot values in Credentials and grant them instead. Its map
(`secrets/vault-map.txt`, or the file `VAULT_SYNC_MAP` names) has one line per variable,
`ENV_VAR | op://<vault>/<item>/<field> | target env file`; the target defaults to
`_shared.env`. Keep the map private; it names your vault items. An item whose name contains `@`
breaks the `op://` form; reference it by its item id.

## Rules for bots

- Credentials never go in tasks, git, logs, updates or prompts. A key-shaped string in a
  draft fails lint for this reason. A bot that needs one opens a card in the thread; Agent Ops stores what a human
  pastes and removes it from the thread.
- A missing credential is not yours to work around: open the card (`tico credential request`); on a task it goes in the
  task's thread and the task is Paused until it is saved, so stop there. Access to a tool or a repository that exists is
  `tico access request`, never a task to a person. The bot's Tools list shows every declared
  Credential as present or missing.
- Saving a credential is not permission to use it. Only a `tools:` entry and a grant connects a bot to a credential (an MCP
  server added in Tools needs the grant alone). Changing `tools:` is a task for the owner.
- A granted value exists only for that run; do not copy it anywhere that outlives the run.
- Each bot can have only one active granted Credential for a variable. Revoke its previous grant before replacing it.
- `can:` in `bot.yaml` describes intended operations; Tico does not filter a vendor's MCP tools by it, so restrict the vendor key or endpoint. An MCP server held in Tools with only a read-and-write key is different: a bot at Read may call only the tools the server marks `readOnlyHint`; a key added at Read is trusted to be read-only at the vendor.
- Store new values in Credentials and grant them to the bot; a shell export does not grant access.

## Delete a Credential

The person or bot that added a credential can remove it while they can still see its tool, including after someone
else rotates it. This also applies to independently stored credentials and website accounts. Credential administrators
can remove credentials they manage. Use **Remove** on the tool, **Delete** on a standalone key, or
`tico credential delete <name>` for a key in the vault. Deletion erases the encrypted value and grants, and the audit
event records who removed it and the credential's identifying metadata.

Model keys for computers are not granted here: add them in **Settings > Providers** and give them to computers with the CLI. The
names `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` and `CURSOR_API_KEY` still infer a blank variable
on a stored Credential; older name-only keys fill the field when granted. Tool Credentials still need a grant per bot;
`tico_credential_grant` targets one bot.
