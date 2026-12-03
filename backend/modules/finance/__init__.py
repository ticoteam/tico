# pyright: strict
"""Finance: the books, budgets and holds (finance/, strict), the Finance Owner (bookkeeper.py), the bills address
(bills_address.py) and Finance's routes (finance_routes.py, finance_ads_routes.py). It reaches Core by registering
itself (registration.py, from backend/api_routing.py `register_modules`; its routes from backend/app.py), and Core
imports none of it (backend/modules/__init__.py)."""
