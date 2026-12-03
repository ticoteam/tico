# pyright: strict
"""Non-Core modules: product areas that sit on top of Tico's Core. Each subpackage may import Core and the other
modules here. The boundary: Core imports nothing from here, and a module reaches Core by registering itself in
backend/app.py or backend/api_routing.py: Core has a hook where it needs the module, and the module's registration
fills it (Support: backend/modules/support/registration.py; Growth: backend/modules/growth/registration.py; Slack and
Calendar: backend/modules/channels/registration.py through backend/channel_hooks.py; each called by
api_routing.register_modules). Every module registers, so a Core import of one is banned by scripts/landmines.py
`core-imports-module`. The one exception besides backend/app.py and backend/api_routing.py is the demo command,
backend/demo/__main__.py, which may import every module but Growth.

Nothing is imported in this file, so `python -m backend.demo` still loads demo_clock before any other module."""
