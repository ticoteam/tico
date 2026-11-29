# pyright: strict
"""Non-Core modules: product areas that sit on top of Tico's Core. Each subpackage may import Core and the other
modules here. The boundary: Core imports nothing from here, and a module reaches Core by registering itself in
backend/app.py or backend/api_routing.py. Core imports that predate the move (Support's, in auth.py, scheduler.py,
watchers.py and others, and the channels' in channels/) are held at their count by scripts/landmines.py
`core-imports-module`: none may be added, and each one turned into a registration lowers it.

Nothing is imported in this file, so `python -m backend.demo` still loads demo_clock before any other module."""
