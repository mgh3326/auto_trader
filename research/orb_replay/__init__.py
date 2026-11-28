"""ORB 1-bar vs 2-bar rule replay on Alpaca SIP 1-minute bars (research only).

The rule is fixed by hk 7197 and must not be tuned. ``rules.py`` is the pure
engine (bars in, per-day result out), ``fetch.py`` reads ``GET /v2/stocks/bars``
from the single allowed host, ``sessions.py`` takes the XNYS calendar,
``report.py`` writes JSON/markdown/manifest outside the repo and ``cli.py`` ties
them together. No app, database, broker or scheduler import; see ``README.md``.
"""
