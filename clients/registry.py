"""The employee registry as the local tools read it: `registry/employees.yaml` merged with each
repo's `bot.yaml` (older: `employee.yaml`), and the small rules that hang off an entry.

  load_registry()                 -> (defaults, [entry, ...])    the raw file
  load_people()                   -> dict                        the raw registry/people.yaml
  merge_employee(entry, defaults) -> dict                        defaults < entry < bot.yaml
  declared_env_keys(emp)          -> [KEY, ...]                  what the `tools:` block (older: `access:`) needs

The cloud keeps its own copy of every entry (`backend/settings_admin.py`); this module is for
the tools that run on a Mac beside the repos, such as `clients/preflight.py`.
"""

import os
import re
from pathlib import Path

import yaml

from clients.manifest import manifest_path, repo_dir, tools_of

HUB_DIR = Path(__file__).resolve().parents[1]
# An environment keeps its own registry; TICO_REGISTRY_DIR names it (backend/config.py does the same).
REGISTRY_DIR = Path(os.environ.get("TICO_REGISTRY_DIR") or HUB_DIR / "registry")
# Employees are siblings of the hub checkout. TICO_PROJECTS names the folder when this
# checkout is somewhere else (a worktree), the way the runner's --projects does.
ROOT = Path(os.environ.get("TICO_PROJECTS") or HUB_DIR.parent).expanduser()
CREDENTIAL_PROFILE_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def load_registry(path=None):
    """The raw registry file: (defaults, [entry, ...]). Entries exist whether or not the repo does."""
    doc = yaml.safe_load((path or REGISTRY_DIR / "employees.yaml").read_text())
    return doc.get("defaults") or {}, doc["employees"]


def load_people(path=None):
    """The raw people roster (`registry/people.yaml`); `backend.people.load` normalises it."""
    return yaml.safe_load((path or REGISTRY_DIR / "people.yaml").read_text()) or {}


def merge_employee(entry, defaults, root=None):
    """One employee as the tools see it: defaults < registry entry < the repo's bot.yaml (older: employee.yaml)."""
    d = repo_dir(root or ROOT, entry["name"])
    m = {}
    mp = manifest_path(d)
    if mp.exists():
        m = yaml.safe_load(mp.read_text()) or {}
    return {**defaults, **entry, **m, "dir": d}


def declared_env_keys(emp):
    """Secret names the employee's `tools:` block (older: `access:`) says it needs, in order, deduped."""
    keys = []
    for a in tools_of(emp) or []:
        k = a.get("env") if isinstance(a, dict) else None
        if k and k not in keys:
            keys.append(str(k))
    return keys
