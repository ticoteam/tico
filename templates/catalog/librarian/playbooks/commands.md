# Commands

Use these, with the arguments shown. `<...>` is a value you fill in; `[...]` is optional. Each line says what the command
does and what it returns. For any other command, run `tico <group> --help` first. Never guess a command or a flag.
`tico` has no `--version` flag; `tico whoami` says who you are.

## Answer a question

- `tico doc search "<words>"`: matching sections with the doc's id, path, title and excerpt. `--team` for team docs only,
  `--manual` for the Tico manual only.
- `tico doc read <id or path>`: one doc in full, with its version, updated date and author. An indexed external doc:
  `tico doc read external:<id> --revision <commit>`.
- `tico doc list [--prefix <folder>/] [--limit 500]`: internal docs by path, with id, version and updated date.
- `tico doc history <id or path>`: the doc's versions.
- `tico doc link-list`: the linked docs, with address and description.
- `tico doc fetch <url>`: a public link as text, and its links. It runs on this computer.
- `tico file search "<words>"`: files you may read, by title and text. `tico file read <id>`: one file as text.
- `tico doc search "<words>"`: team docs you may read. `tico task list --pipeline <pipeline>` / `tico pipeline events <pipeline>`: pipeline tasks and stage transitions.

## Map and docs

- `tico doc write _librarian/<name>.md --title "<title>" --body-file <file.md> --note "<what changed>"`: creates or replaces
  one of your docs. Write only under `_librarian/` and `FAQ.md`.
  To change a doc someone else saved last, read it first and add `--base-version <the version you read>`;
  a refusal names who saved since: read it again and redo your change on their version.
- `tico api GET "docs?limit=500&cursor=<next_cursor>"`: the next page of the doc list, when `tico doc list` has a cursor.

## Tasks and messages

- `tico task list [--owner <id>]`: open tasks, with ids, titles and versions. Check it before you create a task.
- `tico task show <task id>`: one task: its version, what it waits on, what is missing and what you may do next, with its history.
- `tico task create --owner <person id> --title "<title>" --message "<text>"`: one task for a person, when a playbook says so.
- `tico task comment <task id> "<text>"`: adds a note to a task.
- `tico task done <task id> -m "<result>" --version N`: finishes a task you own.
- `tico task comment <task id> "@<person> <one sentence>"`: asks a person on the task; their Reply wakes you. One question per task at a time.
- `tico message send <bot or person> "<text>"`: a message. Only where a playbook names the recipient.
