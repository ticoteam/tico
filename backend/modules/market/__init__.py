# pyright: strict
"""Market's files moved under backend/modules/ (C-5d): the Strategy page's market cards (market_strategy.py) and the
company file's market part (market_company_file.py). The rest of Market (backend/market*.py) is still at the top of
backend/. Non-Core: it imports Core, and Core reaches it only through backend/area_hooks.py, which
backend/modules/areas/registration.py fills."""
