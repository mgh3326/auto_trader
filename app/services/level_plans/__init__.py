"""hk 7464 — level plans (price levels first, orders later).

The producer turns stored price history and point-in-time non-price inputs into
a buy zone (limit and maximum price), a whole-share/decimal size, a sell
target, a stop, an invalidation level and an expiry for the top candidates of
each market. Plans are stored append-only and served read-only to fillwire,
which places orders when the market reaches the levels. This package never
sends an order, never touches a ledger and never runs on a schedule.
"""
