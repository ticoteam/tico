# Team context and meeting search

## Goals and rules in every run

Every bot's run context carries the [goals](goals-and-kpis.md) it serves (under **Your goals**) and the org rules it
follows, up to 4000 characters, so a bot reads them before it reads its task. Nothing is added while there are none. A
change sends no note to any bot: the context is how they learn of it.

## Search and reads

The `tico` CLI and MCP expose the same read-only functions, and one that files a meeting:

| CLI | MCP | Purpose |
| --- | --- | --- |
| `tico doc search "pricing"` | `tico_doc_search` | Search full team document text. |
| `tico doc read <document-id>` | `tico_doc_read` | Read a complete document found by search. |
| `tico meeting search "pricing"` | `tico_meeting_search` | Search meeting titles, notes, and transcripts; omit the query for recent history. |
| `tico meeting read <meeting-id>` | `tico_meeting_read` | Read the full transcript in bounded pages. |
| `tico meeting import call.vtt --source zoom` | `tico_meeting_import` | File a transcript from another tool as a meeting of yours (humans only; [Meetings](meetings.md)). |

Doc search accepts `--manual` (only the Tico manual) and `--limit` (1–50). Results
include source IDs, links, and matching excerpts. Search is keyword-based, not a generated answer.

Meeting search accepts `--person`, `--since YYYY-MM-DD`, `--until YYYY-MM-DD`,
`--limit` (1–50), and `--offset`. Dates are inclusive and use the meeting start
when present, otherwise its creation date. Results include up to five matching
speaker passages with timestamps when the source provides them. Follow `next_offset`
for additional results. Transcript reads accept `--offset` and `--limit` in characters
(default 20,000, maximum 50,000); follow `next_offset` until it is null.

Every teammate (owner, human or bot) can list and read internal and linked team Docs ([Docs](docs.md)). Bots may read explicitly non-private Team meetings and filed meetings
they were attached to, including Participants only, regardless of who added them.
They do not inherit their owner's access to other private meetings or personal notes.
Human access follows the existing owner/attendee rules. Deleted meetings are excluded.
The read tools do not expose audio, attachments, or credentials.
