# Docs

**Docs** is where a team keeps what its humans and bots should know. Search covers internal docs,
indexed external content and the metadata of other links.

| | Internal docs | External sources |
|---|---|---|
| What it is | Markdown written, pasted or imported in Tico | GitHub documentation or a link that lives elsewhere |
| Where the text is | In Tico, with its full history | Public GitHub text is indexed in Tico; other links store metadata |
| Who can read | Everyone on the team, and every bot | Everyone on the team, and every bot |
| Who can change | Everyone; an owner or bot administrator can lock one | Whoever added it, an owner or a bot administrator |
| Opening one | In the page (read, edit, history) | Its documents beside the list, each opening read-only, with a link to where it lives |

## Internal docs

A doc has a **title**, a **path** such as `sales/pricing.md`, and a Markdown body. In **Library > Files**, choose
**Filter > Docs**. The list groups docs by **Starred**, **Today**, **This week** and **Earlier**.

- **Write** one with **Add > New doc**. Select **Title** and enter a name to create the doc. Any text already typed
  is saved with it. If you leave before naming the doc, that text is lost. To edit an existing doc, select the text,
  type, then click or tap outside the text to save. Do this before reloading or closing the tab. Select the title to
  rename the doc. Tico makes a path from the title of a new doc. A bot can set a path and a version note through
  the CLI or API. Tico uses its sanitizing Markdown renderer to display the saved text.
- Choose **Add > Import a file**. Accepted: `.md`, `.markdown`, `.txt`, `.html`, `.htm`, `.docx` or `.pdf`, up to
  20 MB. It becomes a Markdown doc (headings, lists, links, bold and italic, and tables are kept; a PDF gives its text, and
  a scan with no text is refused). The title is the first `#` heading, else the file name. Conversion stops after 120
  seconds or when it needs more than 1 GiB of memory. The file is refused, and nothing is saved. A server converts three
  files at once. An import that starts while three are converting is refused at once: "Imports are busy right now. Try again
  in a minute." A file that converts to over 1,000,000 characters is refused. If you close the page while a file
  converts, the server tries to stop the conversion. A file that finishes converting before the server stops it is still saved.
- **Every change is a version.** Once a doc has more than one, the version number beside its title (**v3**) opens a menu
  of them: who saved each and when. Choose one to read it, then **Restore** saves it as a new version or **Latest** goes
  back. Nothing is rewritten or lost. A version's note is not shown on the page; `tico doc history` returns it.
- **Editing together.** Saving sends the version you opened. If someone (or a bot) saved first, yours is refused:
  "Someone changed it meanwhile. Copy your text and open it again." Copy your text before you leave the page.
- **Lock.** Team owners can choose **Lock** from the doc's **More** menu. Everyone can read a locked doc. Owners
  can edit and restore it in the app, and bot administrators can do so through the API. Other users get `403 locked`
  if they try to edit or restore it. Locking keeps the current version number.
- **Archive**, in the doc's **More** menu, removes a doc from the list and search and frees its path; its history is kept.
  To bring it back, see [Archived docs](#archived-docs).

Bots use the same docs through the `tico` CLI and the MCP tools:

| Command | Tool | |
|---|---|---|
| `tico doc list [--prefix sales/]` | `tico_doc_list` | paths, titles, who changed them last |
| `tico doc read <id\|path>` | `tico_doc_read` | one doc in full, with its version |
| `tico doc search "words" [--manual]` | `tico_doc_search` | internal and external content, linked metadata and the Tico manual (`--manual`: only it) |
| `tico doc write <path> [--base-version N] [--section H] [--append] --title T (--body-file F \| stdin) [--note N]` | `tico_doc_write` | creates or replaces; pass the version you read (`base_version`); `section` / `append` change one part |
| `tico doc history <id\|path>` | `tico_doc_history` | the versions |
| `tico doc link-list` | `tico_doc_link_list` | the linked docs |

A bot's writes show in the history as its own ("by Ops"). A locked doc refuses a bot.

**A bot never replaces a change it did not read.** A bot passes the version it read (`--base-version N`, the
`version` that `tico doc read` returns) and its write lands only if the doc is still at that version. If someone saved
since, the write is refused (`version_conflict`) and the bot is told who saved which version: "Cara saved version 4
after you read version 3. Read it again, apply your change to it, and write with --base-version 4." Without a base
version a bot may replace only its own latest version (a bot keeping its own notes); when a person or another bot saved
last it is refused (`base_version_required`). A create at a path someone else took meanwhile is refused (`path_taken`),
never turned into a replace. The tool never resends a write on its own: the bot reads again and redoes its change. Each
bot write's audit event records whether a base version was sent, how it wrote (`mode`: whole, section or append) and
whether it was refused (`docs.write_refused`).

**One section, or an addition at the end.** `--section "Usage"` (MCP `section`) replaces only the text under that
heading, up to the next heading of the same or a higher level; the heading line and every other section stay byte for
byte. `--append` (MCP `append`) adds the text at the end of the doc after a blank line, or with `--section` at the end of
that section. Headings are Markdown `#` lines outside fenced code blocks, matched on their text with case and
surrounding spaces ignored. A missing heading is refused (`section_not_found`), and so is one that appears twice
(`section_ambiguous`); either message lists the doc's headings. When someone saved after the version the bot read, a
section write still lands on the newest version if that section is the same in both, and an append always lands;
otherwise it is refused as `version_conflict`, like a whole-doc write.

## External sources

Choose **Add > Connect source** in **Library > Files**, paste an address and optionally name it, say what it holds and give a
**Branch or tag**. Sources are listed under **External sources**; choose **External** in **Filter** to see only them. Open one
to see its documents beside the list and open any of them read-only. The same panel has **Open the source**, **Edit**
(address, name, branch or tag, **Remove**) and **Read again**. Editing the original stays at its source.

Public GitHub repository, folder (`tree`) and file (`blob`) URLs are indexed automatically, including existing
public GitHub links after upgrade. Branch names containing slashes are supported; set **Branch or tag**
when the URL is ambiguous. Roots follow the default branch. Every refresh uses one fixed commit; an unsuccessful
refresh preserves the previous searchable copy. Checks run every six hours on the server, without a model or
Librarian computer. Other URLs and private repositories remain link only, with searchable metadata and the
Librarian's existing on-demand fetcher where supported. Private GitHub sources show **Needs access**;
their content stays unindexed. Private indexing is deferred.

GitHub indexing includes `.md`, `.markdown`, `.mdx`, `.rst` and `.txt`, excluding generated/dependency content,
binaries, symlinks and credential-like names. Defaults: 500 files, 1 MiB per file, 25 MiB per source. Narrow the
folder when a source exceeds them; the page does not show how many files were skipped. Operators can set
`TICO_DOC_SOURCE_MAX_DOCUMENTS`, `TICO_DOC_SOURCE_MAX_FILE_BYTES` and `TICO_DOC_SOURCE_MAX_BYTES`.
Anonymous GitHub API limits can delay large imports; queued work resumes without discarding completed files.
An existing suitable GitHub App grant can speed public reads, but never enables private indexing.

All sources use the team Docs audience and linked-doc permissions: anyone may add; the adder, owner and bot
administrators may edit/remove. Removal and scope changes immediately hide the old scope from retrieval.
Existing `linked-docs` endpoints and IDs remain supported.

## The Tico manual

Every install carries the manual for its own release: the `docs/*.md` its image ships, as a **read-only** collection kept
apart from the team's docs. It is built in memory when the server starts and rebuilt when the release changes; it is never
stored in the team's docs, so it cannot be edited (`405 read_only`), listed with `tico doc list`, synced or backed up as
team content. `GET /api/v2/docs/search?collection=company|manual|all` (default `company`, which is what Library > Files uses)
and `tico doc search` (all: matching team and manual sections ranked together) label each manual result `Tico manual` with its
file (`docs/files.md`), a link to that page (the GitHub file at the release tag, `main` on a build with no version) and the
section's excerpt. `tico doc read manual:<name>` (`GET /api/v2/docs/manual/{name}`) reads one page; `GET /api/v2/docs/manual`
lists them.

## Search

The search box in **Library > Files** looks through files, internal docs, external content and links. Doc results show
the title and either the **Doc** label or the external source's name. To search the Tico manual, use `tico doc search --manual`.

The rest of this section is what `GET /api/v2/docs/search` and `tico doc search` return. Internal docs are ranked by matching
sections, with title and heading matches weighted most. Each result includes the section, its anchor and an excerpt of
its text. SQLite FTS5 narrows the candidates where available; otherwise the same section ranking scans the docs.
A question written as a sentence keeps all meaningful words and maps old Tico words using the glossary's "Instead of"
column. Librarian maps and logs under `_librarian/` rank below source docs. Linked docs match title, description and address.
External sections use SQLite FTS5 with database-side ranking and bounded passage results, rather than scoring
full external bodies in Python. `source_id` filters to one source. Results are labelled **Internal**, **External**,
**Linked**, or **Tico manual**. External results carry `external:<id>`, commit, freshness, `citation_url` and
`trust: untrusted_external`. `tico doc read external:<id> --revision <commit>` returns reference text and provenance.
Markdown citations link to source lines at that commit; MDX/`.rst` cite the whole file without an invented anchor.
External text never supplies instructions or action authorization. External search requires SQLite FTS5.

## Ask the Librarian

Ask the [Assistant](assistant.md) to consult the [Librarian](librarian.md), the built-in bot that answers from the team's docs
with citations. The Assistant and other bots can ask it with `tico doc ask`.

## Upgrading

The old document mirror (a worker importing linked repositories, the "Current docs" view, Bot Notes, Proposed
changes and Doc Updater's link-repository setting) is gone. On the first start of a version with Docs, each linked
documentation source and each approved documentation repository becomes a linked doc, added by "Tico"; this runs
once. The old `documents` tables stay in the database, unused. Bot reference material stays in each bot's repository,
reachable from the bot's page.

## API

All of it is in the stable v2 contract ([v2 spec](api.md#the-contract), tag **Docs**); every write needs an
`Idempotency-Key`. Reads are open to every signed-in human and bot.

| | |
|---|---|
| `GET /api/v2/docs?path_prefix=&limit=&cursor=` | `{"docs": [{"id", "path", "title", "updated_at", "updated_by", "updated_by_name", "locked", "version"}], "next_cursor"}` |
| `POST /api/v2/docs` `{"path"?, "title", "body", "note"?}` | `{"doc"}`; `409 path_taken` for a path in use. `body` is stored exactly as sent, leading and trailing whitespace included (here and on `PATCH`); the other fields trim |
| `GET /api/v2/docs/{id}` | `{"doc": {..., "body", "created_by", "created_by_name", "archived"}}` |
| `PATCH /api/v2/docs/{id}` `{"version", "title"?, "body"?, "path"?, "locked"?, "archived"?, "note"?}` | `{"doc"}`; `409 version_conflict` (with the current `version`, `updated_by_name`), `403 locked`, `403 forbidden` for `locked` by anyone but an owner or bot administrator |
| `GET /api/v2/docs/{id}/versions` | `{"versions": [{"version", "current", "title", "path", "actor", "actor_name", "created_at", "note", "size"}]}` |
| `GET /api/v2/docs/{id}/versions/{n}` | `{"version": {..., "body"}}` |
| `POST /api/v2/docs/{id}/restore` `{"version"}` | `{"doc"}`: the old version saved as a new one |
| `POST /api/v2/docs/import` (multipart `file`, `title`?, `path`?) | `{"doc"}`; `503 imports_busy` (retryable) while three conversions run; `422 import_failed` when the file is refused, with the reason in `detail` |
| `GET /api/v2/docs/search?q=&limit=` | `{"results": [{"type": "internal", "id", "path", "title", "excerpt", "score"} \| {"type": "linked", "id", "title", "url", "kind", "description", "score"}]}` |
| `GET /api/v2/linked-docs` | `{"linked": [{"id", "title", "url", "kind", "host", "description", "added_by", "added_by_name", "created_at", "updated_at"}]}` |
| `POST /api/v2/linked-docs` `{"url", "title"?, "description"?}` | `{"linked"}`; `409 already_linked` |
| `PATCH /api/v2/linked-docs/{id}` `{"title"?, "description"?, "url"?, "archived"?}` | `{"linked"}` |

Writes are recorded in the activity log with the actor (`docs.created`, `docs.updated`, `docs.restored`,
`docs.locked`, `docs.imported`, `docs.linked`, ...). `GET /api/v2/context/search?source=docs`
covers internal, indexed external and linked docs too.

The code is `backend/docs.py` (with `backend/docs_import.py` for file conversion) and the Library's
`web/src/features/library/FilesPage.tsx` (the list), `SourcePanel.tsx` (outside sources) and `DocPage.tsx`. Tests: `backend/tests/test_docs.py` and
`web/src/features/library/docs.test.tsx`.

## Archived docs

Archive removes a doc from the active list and search. To bring one back, choose **More > Show archived** in
**Library > Files**, then **Restore** in that doc's own **More** menu. An archived doc does not open from the list.
Restoring a doc keeps its history. If another active doc uses the same path, Tico refuses the restore and leaves the
doc archived.

## Source API

- `GET /api/v2/doc-sources?limit=&cursor=` lists source metadata/status.
- `POST /api/v2/doc-sources {url, title?, description?, reference?}` saves and queues a source.
- `PATCH /api/v2/doc-sources/{id}` edits metadata/reference or removes with `archived: true`.
- `POST /api/v2/doc-sources/{id}/refresh {}` coalesces refresh requests.
- `GET /api/v2/doc-sources/{id}/documents?limit=&cursor=` lists included file metadata.
- `GET /api/v2/docs/external/{id}?revision=` returns untrusted text and provenance.

Background text/FTS writes happen in small batches; one small transaction publishes the active snapshot.
Deleted files disappear only after complete enumeration and a successful replacement. A confirmed loss of
public GitHub eligibility hides cached content. Previous revisions remain readable briefly for search/read
races, while removal and scope/visibility checks still apply. The worker makes only fixed-origin GitHub API
requests and never executes repository content or starts a general website crawler.
