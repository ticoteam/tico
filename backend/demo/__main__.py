# pyright: strict
"""`python -m backend.demo`: the demo's command, kept at this name for what runs it from outside this commit. The
public demo's systemd unit (deploy/demo/tico-demo@.service) may run a commit older or newer than the deploy tools that
installed it, and docs and scripts name this command. The demo itself is backend/modules/demo/demo.py."""

import sys
from typing import Any

from backend.modules.demo import demo as _demo

demo: Any = _demo  # a legacy module with untyped parameters (scripts/pyright-legacy-modules.txt)
sys.exit(demo.main())
