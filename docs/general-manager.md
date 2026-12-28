# General Manager

The General Manager is a built-in bot that keeps tasks moving without anyone having to look. It reports to the
owner, and the other built-ins (Agent Ops, the [Librarian](librarian.md), the Rules and Tools Owners, the Loop Agent,
and the Design, Updates and Automations Owners when the team hires them) are its team, the General group on the chart. It runs on Haiku 5.5 at low
effort. Every team has it: it is added when a team is set up, and an existing team gets it on upgrade. It is **on by
default**. The owner can pause it (`POST /api/v2/general-manager/turn-off`, `tico general-manager bot off`); pausing keeps its
history and `turn-on` wakes it again.

It tidies tasks, never the work. It does not touch bots, credentials, computers, sends or spending.

## What it manages

The General Manager is the manager of the [General pipeline](tasks.md#pipelines-and-stages). The never-stuck check hands
it a General task whose owner bot tried three times, a General task that is Late, and one with no assignee. It decides:
reassign, move back, move on, snooze or close. The owner stays the owner.

The bot cannot read or write a private task, or one of a bot it has no access to: it meets the same privacy fence as any
other bot. Nothing handed to it means no run and no model call.

## What it may do

Narrow rights on tasks only, through the ordinary permission system:

- move and close a task, with a note;
- relate and unrelate tasks, and comment;
- reassign a task within the owner's department (anywhere else is refused);
- file a subtask for Agent Ops when the fix is in the setup.

It cannot change a task's number or labels, and it is never a task mover.

## Switches and commands

| Do | API | `tico` |
|---|---|---|
| See whether the bot is on | `GET /api/v2/general-manager` | `tico general-manager status` |
| Pause or wake the bot (owner) | `POST /api/v2/general-manager/turn-off` / `turn-on` | `tico general-manager bot off` / `on` |

The same actions are the MCP tools `tico_general_manager` and `tico_general_manager_set`.
