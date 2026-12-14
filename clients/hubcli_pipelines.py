"""`tico task wait`: a person's shell watching a task until it reaches a stage, a status or a turn (clients/commands/
pipelines.py holds the pipeline tools, and the other `tico task` pipeline leaves as specs). Stdlib only:
hubcli.parser() calls `add` on every `tico` start, so nothing heavy is imported here.

    tico task wait <id> [--stage S] [--status done] [--turn person] [--needs-me] [--tree] [--timeout 30m] [--every 15s]
                                           one JSON line per change; exit 0 when met, 6 when the task ended
                                           without it, 124 on timeout (a person's shell; a bot's turn never waits)
"""

import argparse

WAIT = "task wait"  # runs in hubcli itself, never through remotecli


def add(task):
    """`tico task wait`; `task` is `tico task`'s command group."""
    s = task.add_parser(
        "wait",
        help="wait until a task reaches (or passes) a stage, a status or a turn, or needs you; one JSON line per change",
        description="Wait until a task reaches (or passes) a stage, a status or a turn, or needs you; one JSON line per "
        "change. A person's shell (a bot's turn never waits). Exit 0 when met, 6 when the task ended without it, 124 on "
        "timeout. With no condition it waits until the task ends.",
        epilog="Example: tico task wait 3508775e --tree --stage engineering-release --timeout 2h",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    s.set_defaults(fn=WAIT)
    s.add_argument("id")
    s.add_argument(
        "--stage",
        action="append",
        help="until it reaches this stage or one after it (Done counts): a stage id; repeat or comma-separate for any",
    )
    s.add_argument("--status", action="append", choices=["open", "done", "closed"])
    s.add_argument(
        "--turn", action="append", help="whose turn: snoozed, person, paused, bot, jev, source, tasks, room, by_hand"
    )
    s.add_argument("--needs-me", action="store_true", help="until something on it waits on you")
    s.add_argument("--tree", action="store_true", help="also watch the tasks it files (up to 20)")
    s.add_argument("--timeout", default="30m", help="how long at most: 90s, 30m, 2h (default 30m)")
    s.add_argument("--every", default="15s", help="how often to read it (default 15s)")
