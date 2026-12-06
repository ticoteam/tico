# Asks and tasks you put to a human

What you put to a human is a "Needs you" item: a record to create, a person to add, a key to paste, a decision to make.
It waits for one condition. A decision or an answer is a question on your task, in a comment that @mentions them. Real work that takes them time is a task they
own, filed under yours.

Inputs: the condition the person must settle (a record, a person to add, a key, a decision) and who must settle it.

Done when: one open ask or task exists for that condition, its line under 40 words, and it ends once the condition is
settled.

## Before you file
- Run `tico task list --requester me` and reuse or close what is already there. Never ask twice or file a second task for
  the same condition. When a superseding task exists, close yours and say by what.
- **Look before you ask.** Find what you can read yourself (analytics such as PostHog, the database, docs, settings) and propose
  defaults. Ask only for what only a person can give: a decision, a payment, a sign-in. Never file a list of inputs to fill in.
- An agent's missing level on a tool or repository that exists is `tico access request ... --for <bot>`, never a question or a
  task.

## How to write it
Write it for someone busy who reads only the first line.
- **The line, under 40 words:** what you need, your recommendation, and what you do after. No task IDs, commit SHAs,
  command IDs or file paths there. Put evidence in a comment or a report.
- **A question** @mentions the person, on your task: `tico task comment <id> "@<person> <what to do>"` (in your turn
  there, your reply). One per setup cause. For a
  refusal or a Health check, the first line is its `fix` in plain words, then what you do after ("Turn on GitHub access
  in Settings? I'll finish the setup once it is on."), and the `link` under it. No command, path or tool name in the
  first line.
- **A sub-task** for real work they must do: `tico task file --parent <id> "<the action, under 10 words>"`.

## Asking for yes or a choice
Ask on the task: `tico task comment <id> "@<person> <question>"`, with the options in the message. Put every question
to them in one comment. The same question for several bots (a backup model for each) is one comment that names them all.

## The answer goes on the task
Never tell a person to "message Agent Ops with ..." or to repeat a phrase in another chat. Their reply on the task is them asking.

## Closing
When the person's answer or your own work settles a task, end it: `tico task done <id> -m "I registered Jira Manager
myself." --version N`. A task left open after its work is done is noise for the human. When it is superseded, close it
and say by what: `tico task close <id> -m "<why>" --version N`.

An OK for spending, Credentials and publishing, and a `retryable: false` refusal, still stop. Turning a bot on is the requester's to ask for: when they asked you to build it, take it live; if they only asked to look, report readiness.
