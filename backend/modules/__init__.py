# pyright: strict
"""Product areas, one package each. A package whose name scripts/landmines.py NON_CORE matches is Non-Core: Core never
imports it, and only the feature wiring (backend/app.py, backend/scheduler.py, backend/api_routing.py) registers it."""
