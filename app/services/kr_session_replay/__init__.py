"""Read-only replay of one KR session day per symbol (hk 7589).

``model`` holds the value types, ``segments`` rebuilds the KRX close, the
15:40-16:00 window and the NXT after-market from stored minute bars, and
``evaluator`` fixes a level plan at a decision time and judges its orders
only against stored quotes. ``reader`` is the SELECT-only loader. Nothing in
this package orders, writes a table or imports a broker client.
"""
