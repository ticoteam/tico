# pyright: strict
"""Non-Core modules: product areas that sit on top of Tico's Core. Each subpackage may import Core and the other
modules here; Core never imports a module here (scripts/landmines.py `core-imports-module`). A module reaches Core by
registering itself: backend/app.py and backend/api_routing.py are the only Core files that import from here.

Nothing is imported in this file, so `python -m backend.demo` still loads demo_clock before any other module."""
