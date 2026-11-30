"""The change log's trigger definitions split out of events.py: every moved name still reads as `events.<name>` and is
the moved module's own object; each module loads without events and never reaches back into it (no facade, no import of
events at any time), so it has no import cycle; and the trigger list events.ensure installs is the same list, in the same
order: the task and message triggers, then what a computer is told, then threads, then setup gaps. What stays in events
is everything that writes or reads the log at run time, and every name a test patches (TRIGGERS, the stream's limits)."""

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from backend import events
from backend import events_runner_triggers, events_thread_triggers, events_triggers

ROOT = Path(__file__).resolve().parents[2]

MOVED = {
    events_triggers: (
        "Trigger",
        "_NOW",
        "_row",
        "_needs",
        "_changed",
        "_VISIT_TASK",
        "_ASKED",
        "_task_parties",
        "_ANY_COLUMN",
        "FAN_CAP",
        "_NOT_CARRIER",
        "_fan",
        "_meeting_links",
        "_item_task_refs",
        "_MEETING_ACCESS",
        "_WAS_ON",
        "_WAS",
        "_MEDIA",
        "_MEDIA_TASKS",
        "_RUN_CONVERSATION",
        "_PARTIES",
        "_letters_for_source",
        "_letters_for_task",
        "_letters_for_thread",
        "TRIGGERS",
        "OWN_TRIGGERS",
        "_MARKET_TASK",
        "_setup",
        "SETUP_TRIGGERS",
        "NEEDS",
        "_RETIRED",
    ),
    events_runner_triggers: (
        "RUNNER_KINDS",
        "RELAY_HINTS",
        "_BOT_RUNNER",
        "_ALL_RUNNERS",
        "_TASK_COMPUTERS",
        "_REFRESH_RUNNER",
        "_PLAN_READ_RUNNER",
        "_PLAN_READ",
        "_MIGRATIONS",
        "_WORKTREE_LINK",
        "_tell",
        "_bot_runner",
        "ALL_RUNNERS",
        "HINTED_RUNNERS",
        "_VOICE_HOLDER",
        "_VOICE_HELD",
        "_QUEUE_VOICE_INPUTS",
        "_VOICE_STILL_HELD",
        "RUNNER_TRIGGERS",
    ),
    events_thread_triggers: (
        "_ATTENTION_WHERE",
        "_ATTENTION_CHANGE_WHERE",
        "_OPEN_WAKE",
        "_MESSAGE_ROOT",
        "_RUN_ROOT",
        "_STATUS_QUIET",
        "_bot_status",
        "_bot_status_roots",
        "THREAD_TRIGGERS",
    ),
}


@pytest.mark.parametrize(("module", "name"), [(m, n) for m, names in MOVED.items() for n in names])
def test_each_moved_name_is_the_same_object_through_events(module, name):
    assert getattr(events, name) is getattr(module, name)
    if callable(getattr(module, name)) and hasattr(getattr(module, name), "__code__"):
        assert getattr(module, name).__module__ == module.__name__


def test_each_domain_lists_what_events_re_exports():
    for module, names in MOVED.items():
        assert sorted(getattr(module, "__all__")) == sorted(names), module.__name__


@pytest.mark.parametrize("module", sorted(m.__name__ for m in MOVED))
def test_a_domain_module_loads_without_events(module):
    probe = f"import sys, {module}; print('backend.events' in sys.modules)"
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "False", done.stderr


@pytest.mark.parametrize("module", sorted(MOVED, key=lambda m: m.__name__), ids=lambda m: m.__name__)
def test_a_domain_module_never_reaches_back_into_events(module):
    # No `from . import events` anywhere in it, at the top or inside a function, and no accessor answering Any: the
    # moved code is checked as itself, and a patch of `events.<name>` has nothing in these modules to miss.
    tree = ast.parse(Path(module.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(f"{node.module or ''}.{alias.name}".lstrip(".") for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not {name for name in imported if re.fullmatch(r"(backend\.)?events", name)}
    returns_any = [
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and isinstance(node.returns, ast.Name) and node.returns.id == "Any"
    ]
    assert returns_any == []
    assert Path(module.__file__).read_text().startswith("# pyright: strict\n")


def test_ensure_installs_every_domain_s_triggers_in_their_order():
    # events.TRIGGERS is events_triggers' list, extended in place by events with the other domains' lists, as before
    # the split: one list object, so a patch of events.TRIGGERS still reaches ensure.
    assert events.TRIGGERS is events_triggers.TRIGGERS
    count = len(events.TRIGGERS)
    assert events.TRIGGERS[: len(events_triggers.OWN_TRIGGERS)] == list(events_triggers.OWN_TRIGGERS)
    tail = [
        *events_runner_triggers.RUNNER_TRIGGERS,
        *events_thread_triggers.THREAD_TRIGGERS,
        *events_triggers.SETUP_TRIGGERS,
    ]
    assert events.TRIGGERS[count - len(tail) :] == tail
    names = [name for name, *_ in events.TRIGGERS]
    assert len(names) == len(set(names))
    # Every trigger NEEDS names is one ensure knows, whichever domain defines it.
    assert sorted(set(events.NEEDS) - set(names)) == []


def test_reloading_events_assembles_the_same_trigger_list_again():
    # events builds TRIGGERS from events_triggers' own definitions and the other domains' lists, which stay cached across
    # importlib.reload(events): assembling it again must give the same list, in the same order, as the same object.
    probe = (
        "import importlib, json, backend.events as e\n"
        "held, before = e.TRIGGERS, [list(t) for t in e.TRIGGERS]\n"
        "importlib.reload(e)\n"
        "print(json.dumps({'same': e.TRIGGERS is held, 'equal': [list(t) for t in e.TRIGGERS] == before, "
        "'count': [len(before), len(e.TRIGGERS)]}))"
    )
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True)
    found = json.loads(done.stdout.strip().splitlines()[-1])
    assert found["count"][0] == found["count"][1]
    assert found == {"same": True, "equal": True, "count": found["count"]}


def test_each_trigger_is_five_strings_in_the_shape_ensure_reads():
    for trigger in events.TRIGGERS:
        name, event, table, when, body = trigger
        assert all(isinstance(part, str) for part in (name, event, table, body)), name
        assert when is None or isinstance(when, str), name
        assert event in ("INSERT", "UPDATE", "DELETE") or event.startswith("UPDATE OF "), name


def test_the_runtime_writers_and_patched_names_stay_on_events():
    # These write or read the log at run time, or a test patches them on events: they stay events' own. So do the
    # table and the trigger statement ensure runs, the DDL backend/migrations/ddl_allowlist.txt counts for events.py.
    for name in (
        "ensure",
        "TABLE",
        "_trigger_sql",
        "mark",
        "needs_moved",
        "sidebar_moved",
        "stage_order_moved",
        "tell_runners",
        "queue_voice_inputs",
        "_own",
    ):
        assert not any(hasattr(module, name) for module in MOVED), name
        if callable(getattr(events, name)):
            assert getattr(events, name).__module__ == "backend.events", name
