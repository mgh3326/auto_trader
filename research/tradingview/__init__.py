"""TradingView mirrors of AT rules and an export comparison (hk 7914).

``pine/`` holds one Pine v6 strategy per AT rule. ``compare_exports.py`` reads a
TradingView "List of trades" CSV, replays the same rule on caller-supplied bars
with the AT rule modules, and reports per-trade deltas. Nothing here reads a
database, calls a broker, sends an order or imports an execution path.
"""
