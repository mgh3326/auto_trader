"""One closed outcome per scoring candidate, from stored order and fill evidence.

hk 8468. Read only: every statement is a SELECT inside the caller's read-only
snapshot, and nothing here sends, amends or cancels an order or writes a row.
It sits outside ``app/services/level_plans`` because that package may not reach
order or fill ledgers.
"""
