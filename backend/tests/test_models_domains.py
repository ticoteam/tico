"""The request models split out of models.py (M-9a): every name a domain module defines still reads as
`models.<name>` and is that module's own object, a domain module loads without models.py (so there is no import
cycle, whichever is imported first), reloading models.py keeps the moved objects, and the new modules stay strict with
a reason on each suppression."""

import ast
import io
import re
import subprocess
import sys
import tokenize
from pathlib import Path

import pytest

from backend import models, models_base, models_goals, models_tasks, models_team

ROOT = Path(__file__).resolve().parents[2]
DOMAINS = (models_base, models_tasks, models_goals, models_team)
SKIPPABLE = {"reportUnknownVariableType"}


def defined(module):
    """The names a module binds at its top level, in order: its classes, functions and assignments, not its imports."""
    out = []
    for node in ast.parse(Path(module.__file__).read_text()).body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef)):
            out.append(node.name)
        elif isinstance(node, ast.Assign):
            out += [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            out.append(node.target.id)
    return out


MOVED = [(module, name) for module in DOMAINS for name in defined(module)]


def test_the_domains_hold_the_moved_requests():
    # The identity tests discover their cases from the domains, so a deleted export would otherwise vanish from them.
    assert [len(defined(module)) for module in DOMAINS] == [10, 53, 36, 65]
    names = [name for _, name in MOVED]
    assert len(names) == len(set(names))
    for module, wanted in (
        (models_base, "Contract"),
        (models_tasks, "TaskCreate"),
        (models_tasks, "TaskComment"),
        (models_tasks, "TaskAsk"),
        (models_goals, "GoalCreate"),
        (models_goals, "StrategyDraft"),
        (models_team, "BotRegister"),
        (models_team, "SeatCreate"),
        (models_team, "AccessRules"),
    ):
        assert (module, wanted) in MOVED


@pytest.mark.parametrize(("module", "name"), MOVED, ids=[f"{m.__name__}.{n}" for m, n in MOVED])
def test_each_moved_name_is_the_same_object_through_models(module, name):
    assert getattr(models, name) is getattr(module, name)
    value = getattr(module, name)
    if isinstance(value, type) or callable(value) and hasattr(value, "__code__"):
        assert value.__module__ == module.__name__


def test_models_defines_none_of_the_moved_names_itself():
    # A copy left behind in models.py would be a second class with the same name: the routes and the OpenAPI document
    # would see one, a caller of the domain module the other.
    assert sorted(set(defined(models)) & {name for _, name in MOVED}) == []


@pytest.mark.parametrize("module", [m.__name__ for m in DOMAINS])
def test_a_domain_module_loads_first_without_models(module):
    probe = (
        f"import sys, {module}; loaded = 'backend.models' in sys.modules; import backend.models; "
        f"print(loaded, backend.models.Contract is {module}.Contract)"
    )
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["False", "True"], done.stdout


@pytest.mark.parametrize("module", DOMAINS, ids=lambda m: m.__name__)
def test_a_domain_module_never_imports_models(module):
    tree = ast.parse(Path(module.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in ("models", "backend.models") and not (node.level and node.module is None)
            assert node.level == 0 or node.module.startswith("models_"), ast.unparse(node)
        if isinstance(node, ast.Import):
            assert all(a.name != "backend.models" for a in node.names), ast.unparse(node)


def test_reloading_models_keeps_the_moved_objects_and_twice_is_the_same():
    # In a child process: a reload rebuilds the classes models.py keeps, which would split them in this one.
    probe = """
import importlib, backend.models as m, backend.models_tasks as t, backend.models_team as b
task, contract, heartbeat = m.TaskCreate, m.Contract, m.Heartbeat
for _ in range(2):
    m = importlib.reload(m)
    assert m.TaskCreate is task is t.TaskCreate and m.Contract is contract and m.BotRegister is b.BotRegister
    assert m.Heartbeat is not heartbeat and issubclass(m.Heartbeat, contract)
    assert m.TaskCreate.model_json_schema() == task.model_json_schema()
print("reloaded")
"""
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=False)
    assert done.stdout.strip() == "reloaded", done.stderr


@pytest.mark.parametrize("module", DOMAINS, ids=lambda m: m.__name__)
def test_a_domain_module_is_strict_and_says_why_it_ignores(module):
    text = Path(module.__file__).read_text()
    assert "# pyright: strict" in text.splitlines()[:10]
    comments = [t for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type == tokenize.COMMENT]
    rules = []
    for token in comments:
        assert "type: ignore" not in token.string, token.start
        for m in re.finditer(r"pyright:\s*ignore\s*(\[([\w, ]*)\])?(\s+-\s+\S)?", token.string):
            assert m.group(2), f"line {token.start[0]}: an ignore must name its rules: {token.string}"
            # AGENTS.md: a suppression says why on the same line.
            assert m.group(3), f"line {token.start[0]}: an ignore must say why after ` - `: {token.string}"
            rules += [r.strip() for r in m.group(2).split(",")]
    assert set(rules) <= SKIPPABLE, sorted(set(rules) - SKIPPABLE)


def test_a_moved_validator_still_runs_through_models():
    # One validator per domain, called through the name every caller uses.
    with pytest.raises(ValueError, match="no description"):
        models.TaskUpdate.model_validate({"body": "text"})
    assert models.repo_reference(" owner/name ") == "owner/name"
    with pytest.raises(ValueError, match="https"):
        models.BotDefinitionCreate.model_validate({"display_name": "Sales", "repo": "http://example.com/r"})
    with pytest.raises(ValueError, match="title"):
        models.GoalCreate.model_validate({"owner": "me"})
