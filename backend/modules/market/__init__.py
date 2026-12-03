# pyright: strict
"""Market: the market graph and its narrative pages (market.py), the market by spend and its source catalog
(market_spend.py, market_sources/catalog.yaml), the page monitors (market_watch.py), the weekly briefings
(market_briefing.py), the Strategy page's market cards (market_strategy.py) and the company file's market part
(market_company_file.py); C-5d and M-2 moved them here. Non-Core: it imports Core, and Core reaches it only through
backend/area_hooks.py, which registration.py fills, and through the routes backend/app.py adds."""
