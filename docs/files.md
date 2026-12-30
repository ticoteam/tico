# Files

A bot's page lists **Files** in its right rail: the useful things it created, revised or delivered, newest
activity first, as a plain list of names. Three rows show by default; a small "N more" opens the rest in
place. A bot with more than three files has a search mark and the filter mark (the Library's kinds) on the Files
heading; the search mark opens its field in place. Typing or picking a kind asks the server, so it reaches every file,
not just the ones loaded, and the answer is the whole list narrowed, newest first and paged. Esc, or an empty field
with no kind, is the three newest again; "Less" folds the list and clears both. A bot with no files has no Files
section. A stored file, or a Google Doc, Sheet, Slides or Drive file, opens in
the [review view](#review); any other linked document opens at its provider in a new tab.

## Review

Clicking a file in a bot's Files, the Assistant's Files, Library › Files or a file pill in a thread opens it full
screen at `#/file/<id>` (`?v=<n>` pins a version; `?task=<id>` or `?bot=<slug>` names the chat). The file is on the
left, a chat on the right, and the top bar holds the name, Download and a clock. On a phone the file and the chat
take turns, switched by two marks under the top bar. Esc or ✕ returns to the page underneath as it was; a cold link
draws that page first (the task, the bot, else Library › Files), so closing lands there.

- **The file:** the kinds the viewer shows: pictures, video, audio, PDF, Markdown, text, CSV, HTML in its sandbox,
  and Word files (`.docx`, up to 25 MB), drawn in the browser by the vendored docx-preview (no LibreOffice). The
  viewer, a task's Files and a file's OK in Flow draw a Word file the same way; one docx-preview cannot read shows as
  its card with Download, and a legacy `.doc` only downloads. A Google Doc, Sheet, Slides or Drive file shows Google's
  own `/preview` (signed in as the viewer, nothing passed but the address), with Open in Google beside it. Anything
  else is a card with Download.
- **The chat:** from a task, the task's thread; from a bot's page, its rail or Library, the DM with the file's bot.
  Each message carries `refs.from_page` `{page: 'file', label: <title>, item: {kind: 'file', id, name: 'v<n>'}}`
  for the version on screen (the same reference the [page chat](pages.md) uses). A file no bot owns has no chat.
- **Versions:** the clock lists them (number, when, who), newest first. One picked shows, with a small `v<n>` mark
  that returns to the latest. **Compare with previous** shows a line diff for Markdown, text, CSV and Word files
  (their text).
- **Live:** a new version shows without a reload: the chat's `messages` and `runs` events re-read `/versions`, and so
  does a 60-second poll while the tab is visible. No new event topic.
- **Word files are untrusted.** docx-preview parses the file in the app, but draws it detached from the page with
  pictures as `data:` addresses from inside the file, and without embedded HTML (altChunk), comments or tracked
  changes. The result is stripped of scripts, frames, forms and every `on*` handler; only `http(s)`, `mailto` and `#`
  links stay, and only pictures from inside the file. It shows in the same sandboxed frame as HTML (no scripts, its
  own origin) under `default-src 'none'; img-src data:`, so a picture or font on another site never loads.

## What gets listed

A file is something the bot makes and hands over: a report, a draft, a spreadsheet, an export, a
Google Doc it wrote. Attachments humans send a bot are its inputs and are **not** listed unless the
bot itself publishes or changes them. A git checkout is a workspace, not a file store: only what the
bot publishes appears.

One row is one file. Editing it does not add rows: the row keeps its title, gains a version and an
activity entry, and moves to the top. Sending the same bytes again (a new computer, a lost outbox) is not activity:
the row keeps its place. A new file's time is when its content was written, not when it was copied: the runner sends
each file's last commit time (its modification time when uncommitted) as `modified`, and the server takes it for a new
or changed file, never later than now. Before it uploads anything, the runner dates every file Tico may already hold
(published before times were sent, by another computer of the bot, or new) in one request per 500 files, without the
bytes: `POST /api/v2/files/dates` with `{bot, attempt, files: [{path, digest, modified}]}` (the runner's own call, not
part of the stable API). Only a file of that bot at
that path whose current version has that digest moves, only back, and only while its time is still the copy's (nothing
has happened to it since); the answer's `known` paths are not uploaded. A file put back to an earlier version is sent
again as a new version. One that ran out of tries while the server was unreachable is queued again after the next turn;
one the server refused is not. A whole checkout copied before times were sent
settles in one turn; only the rest is uploaded, 40 a turn. An unchanged upload with an earlier time moves a copy's time
back the same way. Migration
`20261113201012_bot_files_activity_from_content` put rows whose time was only such a re-send back to their last real
activity. A row is identified by the bot, where it came from (its task,
its thread, or bot-wide) and a canonical identity:

| Identity | Meaning |
|---|---|
| `blob-series:<id>` | bytes published from a path, one series per path |
| `google-drive:<file id>` | a Google Doc, Sheet, Slides or Drive file, whatever its URL form |
| `url:<address>` | any other https document, without fragment or tracking parameters |
| `s3:<bucket>/<key>` | an S3 object the bot's computer copied |

## The three kinds

1. **Stored files.** The bytes are in Tico's private blob store (content-addressed, backed up,
   never overwritten). Tico authorizes each open: `GET /api/v2/files/{id}` for the latest version
   and `/api/v2/files/{id}/versions/{n}` for an older one, in the same safe viewer or download as
   any attachment. Adopted legacy attachment IDs keep their original bytes without a version;
   current file lists include an explicit version in their links to those IDs. Tico streams
   authorized bytes or opens a short-lived link on the company's files address when it uses
   [Tico file hosting](#tico-file-hosting).
2. **Cloud documents.** A Google Doc, Sheet or Slides, a Notion page, a Figma file or any https
   document. `tico file link <url> --title "..."` registers the address (http, `javascript:`,
   credentials in the URL and private-network hosts are refused). Open goes to the provider, which
   decides who may read it; the row says "Link opens in Google (requires access)". Tico never
   fetches, proxies or copies the document and never holds a provider token. Each time the bot says
   it edited the document (`tico file touch <id|url>`, or add-link again) the row moves to the top.
3. **S3 objects.** `tico file import s3://bucket/key [--title ...] [--task ...]` runs on the bot's
   computer. It copies the object with the credentials that computer already has (the bot's credentials
   or its AWS environment; boto3, or the aws CLI when boto3 is missing), refuses a type or size
   outside the limits, and uploads the bytes to Tico's store. The object's ETag (and version id) is
   recorded; importing again after the object changed adds a version, importing the same ETag adds
   only an activity entry. Tico never reads a team bucket with its own credentials.

### Links to bucket objects

A raw `s3://bucket/key` opens nothing in a browser. `TICO_S3_VIEW_URLS` maps a bucket to an https base people can
open, comma-separated as `bucket=https://base[/prefix]`, for example
`acme-files=https://d1234example.cloudfront.net`: put a CloudFront distribution in front of the bucket (the bucket as
its origin, with origin access control) and name the distribution's address here. `s3://acme-files/reports/q3.pdf`
then becomes `https://d1234example.cloudfront.net/reports/q3.pdf`, each path segment URL-encoded. Tico shows such
links in task bodies, comments and threads (images as thumbnails, PDFs and documents as cards), and `tico` and the MCP
tools rewrite them in a bot's text before sending. An entry that is not https, names a malformed bucket, or names
`TICO_BLOB_BUCKET` (Tico's own private store, served only through its access checks) is ignored and logged. Whether the distribution is public or behind signed URLs or cookies is the operator's choice; Tico only
rewrites the link and never signs or fetches it. An unmapped `s3://` URI shows as a file chip with a Copy button;
`tico file import` makes it a Tico file that shows inline.

## Publishing

**Explicitly**, from a run (the same tools exist over MCP as `tico_file_*`):

```
tico file publish reports/2026-09-29-pipeline.md [--title T] [--task ID] [--scope task|bot]
tico file link https://docs.google.com/document/d/... --title "Q4 plan"
tico file touch <file id or link>
tico file import s3://bucket/key
tico file list
```

A bot can write only its own files: the authenticated bot decides, never a parameter.

To hand a file to the person it is talking to, a bot attaches it to its message in that thread (its Home, a DM, a
task's thread): `tico thread post <thread> "..." --file <file id>@<version>` for a file already in Tico (the ids
`tico file publish` and `tico file list` print), or `tico thread post <thread> "..." --attach <path>` (repeat for more)
from its checkout. Everyone who reads the message opens it ([Threads](threads.md)). Every bot is told to do this
whenever a reply names a file it made, rather than leave a path on its own disk that nobody else can open.

**Automatically**, at the end of a completed run, the runner uploads new or changed files under
the bot checkout's `reports/` and `artifacts/`, comparing against what it published before. Choose
other folders (or none) per bot in `bot.yaml`:

```yaml
files:
  publish: [reports/, artifacts/, deliverables/]   # publish: [] turns it off
```

A task lists each content once: a report the runner published from `reports/` and the same bytes attached by name
(`tico task attach`) show as one file, the one attached by name. A task's Markdown files also open as tabs in its
window, beside its HTML documents.

Documents, images, video, audio, csv, tsv, json, yaml, md, html, pdf and office files can be published.
Every kind but video and audio is capped at 25 MB. `tico file publish` and `tico file import` take video and audio up to
the server's upload limit (`TICO_UPLOAD_MAX_BYTES`, 2 GiB by default). They stream from disk with a raw body and a
Content-Length, never as base64, and the server hashes the bytes as they arrive. A video or audio file must start with
the container its extension names, or it is refused. Older servers do not advertise `features.file_media_stream`: they
take video and audio only up to 25 MB, and the client refuses a larger one before it reads it.
Automatic file publishing (the runner's) keeps its 25 MiB cap. Task attachments accept up to 50 MB per file
(10 MB on older servers).
Agents attach and publish any work file, as people do (captions, code, archives, hidden files like `.gitignore`),
except a program, known by its extension (`.exe`, `.sh`, `.dmg` and the like) or its first bytes (ELF, Mach-O, or
`#!` on a file with no extension; `clients/bot_files.py` check_program). Credential files such as `.env` and `.pem` are refused. Common document and media extensions can
use words such as “credentials” in their names. Symbolic links
and paths outside the checkout are refused. Uploads go through a durable outbox in the runner's own state with an
idempotency key per file and content, so a restart or a lost reply retries safely and lands once. A
file that could not be uploaded is not linked and never opens nothing.

When the bot's repository is on GitHub and the file is committed and pushed, the version records
the commit and the row offers **View on GitHub** at that exact commit.

A bot's deliverable attached to a task (`tico task attach`) is listed as a file for that task too.
Text attachments preserve indentation, spaces and final newlines. A program or credential-like name an agent attaches
returns a 422 that says why; a person's upload has no type check. The runner never walks a hidden folder (`.git`, `.cache`).

A picture, SVG, HTML page, video or audio clip can also go on a thread reply or task comment as a titled visual
(`--visual PATH --title "…"`); it is stored as a file there and shows inline as a card; video and audio play in it. See
[Visuals in replies](visuals.md).

`tico file archive <id>` also accepts a task attachment's ID. A task participant or a human who may move the task can
archive it, and restore it (`tico file archive <id> --restore`, `PATCH /api/v2/files/{id}` with `archived: false`); the
action is recorded. It stays listed
on the task as archived, with its stored bytes and version history.

## Visibility

- A page's **Who can see it** audience can narrow its inherited visibility for humans and bots; pins and task links
  never bypass it. The maintainer and page managers always pass this audience check ([Pages](pages.md#who-can-see-it)).

A file inherits the visibility of where it came from:

- made for a **task**: whoever can see the task;
- made in a **thread**: whoever can see the thread. A DM's files are visible
  to its participants and to the team owner, who can open DMs. Personal Assistant DMs are the exception:
  only their human sees them, the owner included. In a shared bot thread, only its members do. Anyone else does not learn a file name, a count, a version or an
  activity entry from it, on the bot's page or anywhere else;
- **bot-wide**: anyone with **Read** permission on the bot ([See, Read and Write](permissions.md)). **See** alone lets them reach the bot's page, not read its files;
- a pin widens nothing: a page pinned to a bot's sidebar is read with each reader's own rights
  ([Company](overview.md#sidebar-pins)). Each pin and unpin is in the file's activity (`pinned`, `unpinned`,
  with the place).

The check applies to every list row, the total, metadata, activity, versions and every download.

A bot cannot make a thread's file bot-wide. The owner or a bot administrator **promotes** a task or
thread file to bot-wide, explicitly and never automatically (`PATCH /api/v2/files/{id}` with `promote: true`); the move is
recorded in the file's activity. Archiving (`archived: true`) takes a file off the list; its bytes stay, and it returns when
the bot publishes a changed version or its owner or a bot administrator restores it (`archived: false`).

## API

Stable v2 (`GET /api/v2/openapi.json`): `GET /api/v2/bots/{bot}/files?limit=&cursor=&q=&kind=` (ordered by last
activity, with the visible `total` by default. Pass `include_total=false` to skip counting and get `total: null`
on subsequent pages. `q` keeps files that have every word in their name, path or text, as
[Search](#search) reads it; `kind` is one of the Library's kinds), `POST /api/v2/files/uploads`, `/links`, `/imports`,
`PATCH /api/v2/files/{id}` (title, task, archive, promote), `GET /api/v2/files/{id}/info` (one file as its bot's Files
lists it, plus its `tags`, `metadata`, `parent` and `may_edit`; 404 when the viewer cannot see it), `/activity` and `/versions`. Display names come as `actor_name` and in `actors`, as everywhere in v2.
`POST /api/v2/files/dates` is the runner's own call, not part of the stable API.

Each file in these answers (the list, `/files/mentions` and `/info`) has two kinds. `kind` is the stored kind, which
says how the file opens (`document`, `slides`, `design`, `spreadsheet`, `data`, `image`, `video`, `audio`…).
`library_kind` is the word the `kind` filter takes, as in the Library and Search:

| `library_kind` | Stored `kind` |
|---|---|
| `page` | any, when the file is a page |
| `document` | `document`, `slides`, `design` |
| `image` | `image` |
| `data` | `spreadsheet`, `data` |
| `media` | `video`, `audio` |
| `other` | anything else |

Filter with a file's `library_kind`: a page whose stored kind is `document` is listed under `kind=page`, not
`kind=document`. A stored kind that is not a filter word (`kind=spreadsheet`) is refused with 422 and the word to use.
`tico_file_list` takes the same `kind`.
`GET /api/v2/bots/{bot}/instructions` reads the Computer's latest Instructions snapshot with the bot's Read permission.
It returns `content`, `published`, `updated_at` and `source`; `published: false` means the Computer has not reported content yet.
It never substitutes the bot's description for its Instructions.
`docs/custom-frontend.md` and `examples/custom-frontend` show a bot's Files in a frontend of your own.
Pages, Library › Files, search and deleting for good are below and in [Pages](pages.md).

## Files named in a message

A path or file name a bot writes in a message (`reports/2026-11-12-legal-review-pack.docx`, or a bare
`notes-for-chris.docx`) is a link that opens the file in the review view, as its Files rail does, wherever the message
shows: the bot's chat on its page, the Assistant, task chats and threads, Catch up and updates, in running text, lists
and table cells alike. A page asks the server for every name it draws in one request, `GET /api/v2/bots/{bot}/files/mentions?m=…&m=…` (up to 60), which
answers only names that are exactly one of the bot's files the viewer may see: a path by its path (or the end of it),
a bare name only when no other file the viewer may see has it. A bare name after a folder in the same paragraph or
list item is looked up in that folder first. Anything else stays text; web addresses are links as before. An answer that comes after the
message is drawn links the names in place. The route is in the stable API (`resolveBotFileMentions`), so a custom
frontend or an agent can call it as the [custom frontend guide](custom-frontend.md) shows; the folder-in-the-same-paragraph
rule is the web app's, so such a caller sends the joined path itself.

## Library › Files

**Library › Files** lists every file the viewer may see, across all bots and whoever added it: bots' files and
[pages](pages.md) (bot-wide, on a task or in a chat), task attachments whoever added them, files a person sends a bot in
its chat, links and imports. A file a person attaches to a message in a shared thread stays on that message and is not
listed here. Each row passes the same check as the bot's page, so a file you may not read adds no row, name or count.

- **Filters:** kind (Pages, Documents, Images, Data, Video and audio, Other), bot, team (its bots' files and the
  files on tasks its bots and people own, nested teams included), task, date, pinned and archived. They ride in the
  address (`#/library/files?kind=page&bot=…`). On a phone they scroll sideways.
- **Rows:** title, kind, bot, last updated, and where a page is pinned. A page opens full size; another stored file
  opens in the review view, and so does a Google link; another link opens at its provider.
- **Paging:** newest activity first, 50 rows at a time, each answer capped in bytes, with no total. Cursors are
  encrypted and authenticated; a scan can return an empty page with a continuation past hidden rows.

`GET /api/v2/files?kind=&bot=&team=&task=&tag=&since=&until=&pinned=&archived=&limit=&cursor=`. `tag` keeps the files
carrying that tag ([Tags, metadata and made from](#tags-metadata-and-made-from)).

## Search

Search finds files by title and text: Markdown and plain text as they are, HTML as its visible text (never its
scripts or styles), CSV or TSV by its header and first 50 rows, and a PDF or Word file (`.docx`) by its plain words
(no Markdown marks in the excerpt). Other office files (old `.doc`, Excel, PowerPoint) and scanned PDFs with no text
layer are found by title only. The ranking follows [Docs](docs.md#search): title first, then text, each hit with an
excerpt. Every hit passes the same visibility check as a list row.

Tico indexes a version when it is published. A PDF or Word file is found by its title at once and by its words within
a few minutes: a background pass reads it with the same worker, limits and safety checks as a [Docs
import](docs.md) (500 pages, no password-protected PDFs, Word files with XML entities or that unpack too large are
refused), oldest upload first, each file saved as soon as it is read, 30 seconds a file at most, and no new read more
than 45 seconds into a pass, never while people's imports need every worker. While such files wait, the next pass starts
5 seconds after the last, not a minute. Files attached when a task is made (or a meeting is sent as one) are found by
title at once too. A file it cannot read in time, or at all, stays
findable by its title and the uploader sees no error. The search hit shows the words it was found by, in Library ›
Files and in ⌘K. The first 200,000 characters are kept. A new version replaces
the old words at once, whether it was published or attached to a task. PDF and Word files indexed before their words were read are put back in line once, in the
background, behind every newer upload. A file from before this release is indexed in the background, a few hundred at a time; until then only
its title is found.

`GET /api/v2/files/search?q=&limit=&kind=&tag=`, `tico file search "<words>" [--kind page] [--tag client:acme]`, file hits
in the search box (⌘K), and the Librarian, which searches files beside the docs. With `tag` and no words, the files
carrying it come newest first.

`kind` accepts the Library's kinds (`page`, `document`, `image`, `data`, `media`, `other`). The task's **Link page**
picker searches with `kind=page`.

## Tags, metadata and made from

Three things any file can carry, for whatever a team keeps on its work. Whoever may write the file changes them: its
bot, the bot's managers, the owner and a page's writers (on a task's page, whoever may write that task's pages).
Whoever may read the file reads them, in its details and from `tico file show ID`.

- **Tags:** the company's own tags, as tasks carry them, `client:acme` or `launch`. Only a tag that exists is
  attached (make it with `tico tag create`), never a template, at most 50 on a file. A file's tags show only to its
  readers, each only when they may read that tag. Library › Files and Search filter by one tag
  (`#/library/files?tag=client:acme`); a file the viewer may not read never shows through it.
- **Metadata:** one JSON object of the team's own fields (an ad's id, the angle, the campaign), at most 16 KB. It is
  the file's, not a version's, so it is kept across versions. A key is plain text up to 200 characters; a dot in it is
  no nesting. Setting a key to null removes it. It shows in the file's details as key and value.
- **Made from:** the file this one was made from, a copy or a variant. The writer must be able to read it; a file is
  never made from itself or from a file made from it, and a chain goes back at most 50 files. A reader who cannot read
  the original sees nothing of it.

`POST /api/v2/files/{id}/tags` (`{"add": [...], "remove": [...]}`), `GET` and `PATCH /api/v2/files/{id}/metadata`
(`{"set": {...}, "remove": [...]}`), and `from` on `POST /api/v2/files/uploads` and `/api/v2/pages`. On the command line:

```sh
tico file tag f1 add client:acme
tico file meta set f1 angle=price --json '{"ads": {"meta": "238"}}'
tico file meta rm f1 angle
tico file publish variant.md --from f1
tico file search --tag client:acme
```

The tools are `tico_file_tag`, `tico_file_meta_set`, `tico_file_meta_rm`, `tico_file_show`, and `from` and `tag` on
`tico_file_publish`, `tico_page_publish` and `tico_file_search`. Each change is in the file's activity.

## Signing a PDF

A person signs a task's PDF in Tico: **Sign** on the PDF, at its current version in the task's files or in Library ›
Files, opens sign mode over its pages. **Signature** places
their signature, drawn once with a mouse, pen or finger and kept on their profile for every PDF after (**Redraw
signature** replaces it); **Text** places a short line (a name, a title) and **Date** today's date, both editable. A tap
on a page places the mark; it is dragged to move and sized by its corner. **Save** writes the marks into the PDF for
good in the browser (pdf-lib) and sends it as the file's next version; the version signed stays as it was. **Cancel** or
Escape leaves the file untouched.

Each signing is recorded and never changed: who signed, when, the file, the version signed and the version it made, the
SHA-256 of both, what was added on which page, and the address and browser it came from. The version shows **Signed by
Ana Example · Nov 20, 5:40 AM**. Only the person signs, in their own session: never a bot, a service key, Tico support
or the Assistant. Marks drawn on a version that is no longer the current one are refused (409).

`GET /api/v2/files/{id}/signings`, `tico file signings ID` and the `tico_file_signings` tool read the record for anyone
who may see the file (a bot sees it without the address and browser), so a bot can tell a declaration was signed and
attach the version the signing made. `POST /api/v2/files/{id}/signings` (multipart: `file`, `version`, `marks`) signs;
`GET`/`PUT`/`DELETE /api/v2/me/signature` read, replace and remove the person's signature. A file's versions
(`/api/v2/files/{id}/versions`, a task's file list) carry `signed` on a version a signing made.

## Deleting a file for good

For a file that holds something it shouldn't. **Only the owner** deletes a file for good: **Delete for good** in a
page's menu, `DELETE /api/v2/files/{id}`, or `tico file delete ID` with an owner token. Agent Ops asks the owner to
confirm first.

- Every version's bytes leave every place Tico stored them: this server, the company's bucket and its earlier
  places, and Tico file hosting. Bytes anything else still uses stay: another file, a task or thread attachment, a
  meeting's recording, market evidence, the team icon. Bytes this server wrote in the last two minutes (the same
  bytes, uploaded again) go on a later pass, within a few minutes.
- Its search text and pins go. A page keeps a tombstone with its audience and identity provenance, so deleting it
  never reopens copied content. Saved page references and citations show **A deleted page** for everyone.
- One row stays, titled **Deleted file**, and its activity records who deleted it, when and how many versions,
  without the name or the content. Publishing the same path again makes a new file.
- Its tags and metadata go, and so does its made-from link; a file made from it no longer names it.
- The backup (`TICO_BACKUP_URL`) keeps its copy: files there are only ever added. Remove them there by hand if they
  must go.

## Retention

Versions are immutable and kept unless you stop [Tico file hosting](#tico-file-hosting) and its retention period ends,
or the owner [deletes the file for good](#deleting-a-file-for-good).
The owner or a bot administrator removes a file from the bot's page (`PATCH /api/v2/files/{id}` with `archived: true`). That hides the row
and keeps the bytes; the file returns when the bot publishes a changed version. A bot cannot remove a file.

## Storage

### Prepared file-distribution edge

`infra/files-edge/template.py` renders an **edge-only** CloudFormation template to stdout; it never
calls AWS. The stand-up supplies the private bucket and bucket policy, certificate, log bucket, broker
provisioning, HQ key synchronization and DNS. The template takes `FilesDomain`, `CertificateArn` and
`BucketRegionalDomainName`; it creates the distribution, OAC, key store, functions and response policies.
The distribution stays **disabled** unless `Enabled=true` is passed: enable it only once the bucket policy
and certificate are in place. `LogBucketDomainName` (`<bucket>.s3.amazonaws.com`, ACLs enabled, as CloudFront
standard logs require) and `LogPrefix` (default `cloudfront/`) turn on the standard logs HQ meters delivery
from. Its OAC needs a bucket policy restricted to this distribution's ARN. Keep Block Public Access on;
never grant public reads.

The v1 edge contract is:

- Hosts are `<workspace>-files.<FilesDomain>`; HQ alone writes the lowercase host **label** as the
  edge key-store key (for example `acme-files`). Its JSON value is
  `{"v":1,"prefix":"c/<lowercase-v4-install-uuid>/","signing":{"key_id":"k1","secret":"<64-lowercase-hex>"}}`.
  Host is lowercased before lookup and signature verification. Invalid record versions, prefixes,
  key IDs or secrets fail closed. HQ derives the per-install secret from its master and writes it
  before returning the address to the app; the edge never holds that master. HQ removes the record
  with the company's stored prefix at the end of retention. HQ's `HQ_FILES_KVS_ARN` identifies the store.
  Company S3 write credentials must never grant key-store writes. The signing secret is used as text,
  not decoded as base64. Deleting or rotating the record revokes links; the app must refresh its key.
- The only paths are `/blobs/<2hex>/<sha256>` and `/visuals/<2hex>/<sha256>`, all lowercase and with the
  first two hash characters repeated in `<2hex>`. The request gate checks `e`, `k` and `s`, refusing
  duplicates, expired links and expiry more than 300 seconds ahead. `s` is unpadded base64url
  HMAC-SHA256 over `host + "\n" + original_path + "\n" + e`. It binds the host and namespace before
  rewriting to `/c/<company-id>` plus the original path. Unknown paths get 404, invalid tokens 403.
  Only GET/HEAD proceed. Query strings (including S3 response overrides) and cookies are removed.
- Files always carry `default-src 'none'; sandbox`, `nosniff`, `Access-Control-Allow-Origin: *`,
  `Cross-Origin-Resource-Policy: cross-origin` and `Referrer-Policy: no-referrer`.
- Visuals have their own behavior and response function. The stored Content-Type selects HTML or SVG
  (case-insensitive, before `;`); HTML is normalized to `text/html; charset=utf-8`, SVG to `image/svg+xml`.
  Missing/unsupported type or `x-amz-meta-tico-visual-policy-version` other than exactly `1` or `2`
  returns an empty 404. HTML without a charset is accepted and normalized. Partial visual responses and
  redirects are refused. The app writes a page as written with its reporter script appended (version 2;
  version 1 page copies were cleaned first) and an SVG cleaned (version 1); the edge does not clean or
  inspect the body.
- Policy source is object metadata. `x-amz-meta-tico-visual-ancestors` supplies up to eight whitespace
  separated tokens, each exactly `'self'`, an HTTPS origin matching
  `https://[a-z0-9.-]+(:[0-9]{1,5})?`, or HTTP localhost/127.0.0.1 with an optional port.
  `x-amz-meta-tico-visual-script` supplies up to four quoted SHA256 hashes matching
  `^'sha256-[A-Za-z0-9+/]{43}='$`. Invalid tokens are dropped; an empty slot becomes `'none'`.
  Metadata cannot supply a full CSP or sandbox tokens. Contract changes require a new version at
  the edge first: the app writes pages' copies as version 2 (`VISUAL_COPY` 3 for a page), and an edge
  that still knows only version 1 answers those with a 404 until it is redeployed (the chat's card then
  falls back to its plain page card by itself). SVG copies stay version 1, as they were.

The fixed visual templates (only `<script>` and `<ancestors>` are substituted) are:

```text
HTML v2: sandbox allow-scripts allow-same-origin allow-forms allow-popups allow-popups-to-escape-sandbox allow-downloads allow-modals; frame-ancestors <ancestors>
HTML v1: default-src 'none'; script-src <script>; img-src data:; font-src data:; media-src data:; style-src 'unsafe-inline' data:; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors <ancestors>; sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox
SVG (v1 and v2): default-src 'none'; img-src data:; font-src data:; style-src 'unsafe-inline' data:; frame-ancestors <ancestors>; sandbox
```

Version 2 runs a page as its author wrote it: scripts, forms, storage, popups, downloads, dialogs and
loads from the web. What keeps it from the app is the host: `<workspace>-files.<FilesDomain>` is a
separate site from the app, so `allow-same-origin` gives the page this host's storage, never the app's
cookies, storage or window.

Every visual response sets inline disposition, `nosniff`, `no-referrer`, CORP cross-origin and
`Cache-Control: private, no-cache`, with no CORS. Response functions remove all object metadata,
origin CSP/report-only values (including repeated values), and both header and CloudFront cookie-object
representations of Set-Cookie. They replace CSP with exactly one header. Arbitrary object writers cannot
introduce a directive or sandbox token: a version 1 document stays in an opaque origin, and a version 2
one gets exactly the template above. Body CSP meta tags can only restrict this policy.

Both behaviors also attach an overriding restrictive response policy and remove Set-Cookie/report-only
at the policy layer. CloudFront applies policies **before** the viewer-response function, so the visual
function replaces the fallback CSP without stacking it. When an S3 origin returns an error, CloudFront
skips viewer-response; the restrictive fallback still applies. S3 errors have no object metadata. There
are no custom error-page mappings. All cache TTLs are zero so a company cannot freeze mutable metadata
with its own Cache-Control; the request gate still authenticates every request. Enabling caching later
requires checking metadata invalidation and the same security boundaries.

Run the synthetic handler and wiring checks with `node --test infra/files-edge/edge.test.cjs`.
They execute the exact generated function code with only the key store and clock replaced. No AWS or
team database is used. With Playwright and Chromium installed, the optional builder check
`node infra/files-edge/browser-check.cjs` frames a hostile HTML fixture from another site, as the app
frames the files host: under version 1 it cannot read or write cookies or reach its parent, even with
body/meta/header/metadata attempts to add `allow-same-origin`; under version 2 it has its own origin and
storage but never sees the app's cookies or reaches the app's window.
After approval, stand-up additionally needs actual CloudFront validation and
origin-error/header readback before activation; a local harness cannot prove AWS runtime acceptance.

The prepared Public Suffix List rule for the production base domain also covers `*-files` sibling
hosts: each hyphenated name is one DNS label, so no extra wildcard entry is needed. Publication and
browser uptake are separate deployment gates. The sandbox and cookie stripping remain mandatory
regardless of PSL status.

AWS references: [event and cookie structure](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/functions-event-structure.html),
[error-event restrictions](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/edge-function-restrictions-all.html),
[policy ordering](https://aws.amazon.com/blogs/networking-and-content-delivery/amazon-cloudfront-introduces-response-headers-policies/).

### Server storage

Local disk is the default. The owner can use [Tico file hosting](#tico-file-hosting) or
[the company's own bucket](#a-companys-own-bucket). The server's operator can also configure a bucket.

To use S3 for the server's storage:

1. Create a dedicated bucket in the AWS console, or preview
   `deploy/aws/attachments-s3.sh --bucket acme-files --region us-east-1 --role acme-server`
   and apply it with `--apply`. The script defaults to dry run and creates a private bucket with
   public access blocked, AES256 encryption, BucketOwnerEnforced ownership, and a lifecycle rule
   aborting incomplete multipart uploads after two days. It preserves other lifecycle rules.
2. Grant the server's IAM user or role `s3:ListBucket` and `s3:GetBucketLocation` on the bucket,
   and `s3:GetObject`, `s3:PutObject`, `s3:AbortMultipartUpload`, `s3:ListMultipartUploadParts`
   on its objects. The script installs this inline policy for `--user` or `--role`.
3. For Docker installs, put `TICO_BLOB_BUCKET=acme-files` (or `s3://acme-files/prefix`) in
   `.env` next to `compose.yaml`, then run `docker compose up -d` in that directory to recreate
   the server with the setting. Grant the server role or backup keys the file bucket
   permissions from step 2. For other installs, set it in the server's environment and restart.
   Optionally set `TICO_BLOB_REGION` and `TICO_BLOB_ENDPOINT` for an S3-compatible store.

`TICO_BLOB_CREDENTIALS` selects the source for attachments and desktop downloads:

- `auto` (default, also used for an empty setting): at startup, try the dedicated file keys
  (`TICO_BLOB_ACCESS_KEY_ID` and `TICO_BLOB_SECRET_ACCESS_KEY`) when both are set, then backup
  keys (`LITESTREAM_ACCESS_KEY_ID` and `LITESTREAM_SECRET_ACCESS_KEY`) when both are set,
  then boto3's default chain. The first source whose write check succeeds is used for the
  process lifetime. Setting both file keys therefore gives them first preference.
- `role`: use only boto3's default chain for writes, including server AWS environment settings,
  shared credentials or profiles, and IAM roles.
- `backup`: use only the backup key pair for writes.
- `keys`: use only the dedicated file key pair for writes.

Docker forwards this setting from `.env`. Explicit `backup` and `keys` require both keys;
missing or denied keys produce a Health warning without selecting another source for writes.
If no source passes the check in `auto`, the first candidate remains available for reads.
Uploads return a retryable storage error until a source passes the check, and after a denied
check. Each upload keeps the same client through all parts, completion and abort.
A denied GET or HEAD tries each other configured source once before attachments fall back to
retained local copies. Download links are signed by the source that passed their HEAD check.
Read retries never change the selected write source.

Keys are passed directly to S3 clients, never exported into the server's environment or logged.

### Tico file hosting

A self-hosted company with Agent Tools credits can keep its files in storage Tico runs, served from its own
`ticofiles.com` address. It covers task files, thread attachments, visuals, reports and recordings.
The owner turns it on in **Settings → Providers → Agent Tools**. Tico HQ supplies the storage access and files
address; you do not enter AWS keys. For example, Acme at `acme.example` can use `acme-files.ticofiles.com` for its files.

New files go to Tico storage from then on, without a restart. Existing files stay readable where they are
until the owner chooses to move them. **Settings › General › Storage** shows **Tico file hosting**, its files
address and the controls below.

**Move existing files** shows the file count and GB estimate before you confirm. It copies every file and every
version into Tico storage and checks each copy before switching reads to it. The completed move reports the GB
moved, matching the estimate. The move never deletes the originals. Tico's own copy checks do not incur delivery
charges. If the estimate changes before you confirm, Tico asks you to check the new one. An interrupted move can
be started again to copy what remains.

Files in Tico storage are reachable only through short-lived signed links. Tico checks access on every request,
private-task files stay private, and there is no public listing. Pictures, video and audio open inline from the
company's files address. Web pages and SVG files show inline from it too, so a Mac or local install with no
[visual address](visuals.md#self-hosting) of its own still shows them in threads and on pages: Tico stores a
cleaned copy beside each one (`/visuals/…`, as described above) and, after checking the reader, sends their browser
to a four-minute link to it. A page stored before file hosting was turned on stays an **Open** card until **Move
existing files** copies it. While credits are out or hosting is stopped, a page that already has its copy still
shows inline; a new one is an **Open** card.

When the owner stops file hosting in **Settings → Providers → Agent Tools**, new files go back to the company's own storage: its bucket,
or the server's storage if it has no bucket. **Download all files** offers a ZIP export of every file and version
the owner may open. Files private to someone else are left out, with a count in the export's manifest.
Tico HQ keeps the hosted files for 30 days, emails the owner before deleting them, then deletes them.
The app shows the keep-until date HQ supplies. **Move files back** copies every file and version to the company's
own storage while HQ still keeps them. Download or move the files before that date.

If Agent Tools credits run out, existing files stay readable. New uploads go to the company's own storage until
credits are added. If that storage is unavailable, Tico refuses the upload with a plain reason.
File hosting does not change the visual upload caps: 25 MB for bots and 10 MB for people
([Visuals in replies](visuals.md#types-and-limits)).

### A company's own bucket

In **Settings › General › Storage** the owner enters a bucket, its region, an optional folder in it, and an access key ID
and secret access key. Only the owner, signed in as themselves, can see or change it; a bot, Agent Ops and the Assistant
cannot. Before saving, Tico uses those keys to start and cancel a multipart upload, then writes a small check object
(`<folder>/blobs/…`, about 80 bytes) and reads it back; when any step fails it saves nothing and says which S3 error it
got. The keys need `s3:PutObject`, `s3:GetObject`
and `s3:AbortMultipartUpload` on the bucket's objects (step 2 above, without the IAM role), and `s3:DeleteObject` to
replace the team icon (docs/desktop.md).

Unless Tico file hosting is taking new files, saving this setting sends new files to that bucket without a restart.
It takes priority over `TICO_BLOB_BUCKET` and the server's disk. While file hosting is on, this bucket remains the company's own
storage for when file hosting stops or Agent Tools credits run out.

Files already stored keep opening: Tico tries the bucket taking new files, earlier buckets (newest first), then
the server's storage. When the company's own bucket takes new files, Tico also copies files from the server's disk
into it in the background (**Settings › Status › Health › Details** shows progress). Files in another bucket stay where they are.
**Use the server's storage** selects the server's storage instead of the company's own bucket; it does not stop
Tico file hosting. The bucket stays on the list of places files are read from. Backups (docs/install.md) read each
file from wherever it is stored, so they use the company's keys for its bucket.

The secret access key is sealed with the credential key (`credential.key`, or `TICO_CREDENTIAL_KMS_KEY`) and is
never shown again, logged or returned by the API. Leave it empty to keep the saved one when changing the bucket's folder
or region with the same key ID. A copy made with `python -m backend.devcopy` leaves the company's bucket out.
Only the source kind is reported. Region uses `TICO_BLOB_REGION`, then `TICO_BACKUP_REGION`
when both storage and backups use AWS (both endpoint settings unset), then `AWS_REGION` or
`AWS_DEFAULT_REGION` inside the server, then boto3's default. Docker does not forward the
operator's shell AWS credentials; `AWS_REGION` and `AWS_DEFAULT_REGION` pass through when set. Empty settings are treated as unset. The bucket
script needs Python with boto3 and provisioning rights; it is idempotent. Use a dedicated
bucket since it sets security controls.

Owners receive a read-only `storage` field on `/api/v2/health`: mode (`local` or `s3`), bucket,
region, credential source (`credentials`: `role`, `backup`, or `keys`) after the check,
unique stored files, bytes, and copy counts (`done`, `total`, `failed`). A server on local
storage shows one Not urgent note recommending S3; local laptop installs do not. On startup, an S3
server checks write permission by starting and aborting an empty multipart upload under the file
prefix for each candidate until one succeeds. This publishes no file and needs no delete permission.
A denied check shows a warning such as **S3 storage can't write: AccessDenied on acme-files
(s3:PutObject)**. If creation succeeds but cleanup is
denied, Health instead names the missing `s3:AbortMultipartUpload` permission. The probe uses
5-second connect and 10-second read timeouts with at most two retries, and a five-minute overall
wait, including SDK credential discovery. Concurrent checks share one probe; shutdown does not
wait for an in-flight call, and a canceled probe cannot later select a write source.
Read client credential discovery waits at most five seconds per source and access mode, sharing
one background construction for each, so a delayed credential provider preserves local read
fallback without accumulating workers. Desktop bucket manifest requests share one fetch,
read at most 1 MiB plus one byte to detect oversized manifests, and always close the response.
GET and HEAD use separate read clients with 2-second connect and 5-second read timeouts and
one attempt; upload clients keep their existing timeout budget. These are socket inactivity
limits, not a wall-clock deadline for DNS, credential refresh or a continuously active stream.
Storage stays in S3 mode, new uploads
report the failure, and reads still fall back to retained local copies. After fixing credentials or
permissions, the check repeats every 30 minutes while failing and switches to the first working
source automatically. Retained local files are then copied again. Restarting also repeats the
check. At most one unfinished probe is retained for cleanup, so denied cleanup cannot
accumulate multipart uploads. Rehearsals skip this write check.


With `TICO_BLOB_BUCKET` configured, every new attachment goes straight to private S3 storage.
Without a bucket, local storage keeps laptop and demo installs working. Files are addressed by
SHA-256; uploads larger than 8 MiB use S3 multipart upload. Objects carry their media type, a safe
inline/download disposition, server-side encryption, and
`Cache-Control: private, max-age=31536000, immutable`.

On startup, a server with a bucket copies registered local files in the background. One worker
limits copy upload and verification traffic to 8 MiB/s, verifies the uploaded SHA-256, and records
the bucket location. Authenticated Health shows **Moving files to S3: n of m** and any failure. Local copies stay
on disk; nothing deletes them automatically. Reads prefer S3 and fall back to the retained local
copy. Failed copies retry on the next server start. `/healthz` returns only counts-free liveness and release identity; copy details require sign-in.

`POST /api/v2/tasks/{id}/files` accepts multipart fields `file`, optional `name`, `note`, `ask`
(a JSON string), and `poster` (PNG or JPEG). Uploads spool to private temporary files and are
hashed in chunks. The file limit is 50 MB or `TICO_UPLOAD_MAX_BYTES` if lower. The request limit is 100 MB.
Staging needs enough free disk space for the upload and media processing. Temporary files are
removed after processing; abandoned media staging directories expire after a day.
The JSON `text`/`content_base64` route accepts up to 50 MB of file data.

`tico task attach <id> cut.mp4 --poster poster.jpg --note "Rough cut"` streams from disk when
`/api/v2/config` advertises `features.task_files_multipart`. An older server receives the existing
JSON upload; the client refuses files over 10 MB before reading them. The Computer's automatic
file publishing also hashes and uploads from disk. Video and audio extensions are accepted
alongside the existing document and image types. The local MCP adapter can use `tico_task_attach`
with `path` and optional `poster`; server MCP calls keep using text/base64 and cannot read server paths.

Every file, version, poster, and thumbnail request checks the existing Tico rights first.
`GET /api/v2/files/{id}?v=N` selects a version; `/versions/N` remains supported for stored bot
files. `/poster?v=N`, `/thumb?v=N` and `/preview?v=N` (a Word or Excel file's HTML preview) return 404 when a preview is unavailable; `/preview` answers 202 with no body while the worker is still making it. Tico streams S3 or local bytes, supports HEAD and a single HTTP byte range (206/416; multiple ranges return the full 200 response), and returns a digest
ETag. Versioned responses are immutable for a year; latest responses use `no-cache` and can return
304. Downloads preserve the stored bytes exactly, including JSON whitespace and encoding;
API display-name annotations never change file contents. `X-Content-SHA256` and ETag identify
the whole stored file, including on HEAD and partial (206) responses.
Images, supported video, audio, PDF, plain text, Markdown, and CSV can open inline. SVG,
HTML, and unknown types download. All byte responses retain `nosniff`. PDFs are inline with `default-src 'none'; style-src 'unsafe-inline'`
and no sandbox, allowing the browser PDF viewer. Other types retain the sandbox CSP.

Media fields live on each file version: `width`, `height`, `duration_ms`, `poster_blob_id`,
`thumb_blob_id`, `preview_html_blob_id`, and `media_state` (`pending`, `ready`, `none`). One background worker fills them;
existing versions default to `none` and are not automatically backfilled. New versions are `pending`.
A picture, video, PDF, Word or Excel file posted in a thread (a plain attachment, with no file version) is queued the same way when its
message is written (a `.docx` or `.xlsx` sent as `application/octet-stream`, `text/plain` (an upload part with no type of its
own) or with no type is known by its name, as the web app knows it), only for a type the worker can read on this server and only up to 25 MB; a larger source gets no
preview and is never read for one. The web app draws a chat picture from its `/thumb` (which checks its reader as the
file does, and is 404 until made), falling back to the file itself; messages carry no preview fields. A chat video
shows its `/poster` with a play mark (a plain card when there is none) and plays in place on a tap, read from its
address as it plays; a sound is the browser's player bar; a PDF shows its `/thumb` (page one) and opens full screen.
The picture viewer zooms (pinch, double tap, wheel, − and +, a click for fit or actual size) and swipes only at fit.
Other chat files show as cards that read only part of the file, by byte range: a CSV, TSV or diff's first 16 KB, a
text, Markdown, JSON or log file's first 8 KB, a calendar invite, contact or email's first 16 KB, and a zip's last
64 KB and its directory (at most 256 KB). Opened, a card shows at most 2 MB, 2,000 rows of 200 cells, 5,000 lines or
1,000 names, with Download where that cuts it; JSON shows as written. A Word (`.docx`) or Excel (`.xlsx`) file shows
the HTML preview the worker made of it (`/preview`, drawn like an HTML page's card, with Expand), and its plain chip
until there is one or when there is none (it asks again only while `/preview` answers 202); other Office files (PowerPoint and the old formats) download. An uploaded HTML page (its card reads up to 256 KB) draws in a
sandboxed frame whose own policy lets it load nothing from outside (pictures and fonts only as `data:`), with its
meta, link, base and script tags removed.
Transient storage failures retry with bounded backoff, and a source that fails five passes becomes `none`; permanent
decode failures become `none`.
Missing tools or unsupported media never fail an upload, and a version nothing can be derived from (an SVG, or a
video or PDF without its tool) becomes `none` without being read: in Tico's bucket every read is delivery. Pillow decodes only PNG/JPEG/GIF/WebP in a subprocess capped at 1 GiB memory, 20 CPU seconds,
50 MP and a 30-second timeout (macOS uses parent RSS supervision for memory), and makes thumbnails up to 480 px; without Pillow, PNG/JPEG/GIF/WebP headers still provide dimensions. ffprobe/ffmpeg make
video posters at the earlier of 1 second or 10% of duration, up to 640 px, on one thread and reading local files
only. pdftoppm renders PDF page one. `backend/office_preview.py` turns a Word file into HTML with mammoth
(no pictures) and an Excel file's first visible worksheet (200 rows by 30 columns, plus its sheet names) into a table
with the standard library, numbers as stored and dates or times as Excel shows them where the cell's number format
has one (its 1900 or 1904 calendar), stopping at 256 KB. The archive passes docs_import's size and part caps first.
A part that declares a DOCTYPE or entity refuses the preview: for Excel, the parts it parses; for Word, every part,
pictures included, since a file labels its parts as it likes (an SVG with a DOCTYPE leaves a Word file with its chip). Each tool runs through `backend/limited.py`: 1.5 GiB of address space, 20 CPU
seconds, 10 MiB per file it writes (its output included), a bare environment and its own scratch folder, in a
process group killed whole past the 30-second wall. A supplied poster is preserved.

The standard server image ships poppler-utils (34 MiB). ffmpeg adds 409 MiB, three times the image, so it is left
out: add it in a custom server image for video posters, or supply a poster.
## Task file reviews

Task attachments are versioned by name within their task, across uploaders. Reusing a name
adds a version; an archived name starts a new file, unless the upload names the file it `replaces`. Existing
attachments are v1. Task files
and their versions are listed by `GET /api/v2/tasks/{id}/files`, with notes, questions, all
answers and nullable media metadata. Downloads accept `?v=<n>` for an exact version.
The version's author can edit its note or question through
`PATCH /api/v2/files/{id}/versions/{n}`. File bytes remain immutable. Reviews use the existing
ask/answer messages, so their text remains readable by older Computers.
See [Tasks: Files](tasks.md#files) for the CLI, MCP
and answer contracts.

### Approved versions

`tico file approved <path|FILE[@N]> [--by human|bot:SLUG|any]` (MCP `tico_file_approved`,
`GET /api/v2/file-approvals?file=&version=` or `?path=&digest=`, plus `&by=`) says whether that exact version is
approved. It prints `{approved, by, at, task, question}` and exits 0 when approved, 1 when not (the answer says
`"approved": false`), 2 on bad input. A failed call also exits 1 or 2, with an error answer instead: read the answer,
not only the code. A path is the bot's own file, matched by the sha256 of its bytes now. By default only a person's
verdict counts (an answer to a [file review](tasks.md#files)); `--by` names whose verdicts count instead. The
newest matching verdict on that version decides (Request changes after Approve means not approved), a new version is
never approved by an older one's review, and a deleted task's verdicts stop counting.

`tico file review <path|FILE[@N]> --approve|--changes --task <task> [--note TEXT]` (MCP `tico_file_review`,
`POST /api/v2/file-reviews`) gives a verdict directly, for a company where a bot moves a stage: a bot reviews another
bot's file on a task it can read, when it can open the file. A bot never reviews its own bot's file (403). Bots only: a
person, or a bot acting for one (the Assistant, Agent Ops), gets 403. A person approves a file with their own OK of the
version, asked on the task.

Upload retries verify their idempotency receipt before writing bytes to durable storage.
Multipart retries still parse and hash the incoming bytes to reject changed content, using
short-lived private spools. Parsing, hashing and spool writes run in a worker thread so large
uploads do not block the server's event loop.
