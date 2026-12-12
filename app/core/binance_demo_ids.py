"""hk 8793 — the durable identity of one Binance demo order.

The hk 8701 client order id of an E1 order is a function of the E1 child's idempotency
key and nothing else: not the day the send started, not a reconstructed quantity or
price string. The forwarder passes it to hk 8701's ``submit``, the SQL that joins the
journal to the hk 8701 ledger derives the same value, and the resolver recomputes it
for a child that crashed before its answer was recorded. A test keeps the Python and
SQL forms equal.
"""

from __future__ import annotations

import hashlib
from typing import Final

CLIENT_ORDER_ID_PREFIX: Final = "bdm"


def e1_client_order_id(child_key: str) -> str:
    digest = hashlib.sha256(f"e1:{child_key}".encode()).hexdigest()[:24]
    return f"{CLIENT_ORDER_ID_PREFIX}-{digest}"


def client_order_id_sql(alias: str = "c") -> str:
    """The same value as :func:`e1_client_order_id`, for a journal row ``alias``."""
    return (
        f"('{CLIENT_ORDER_ID_PREFIX}-' || substr(encode(sha256("
        f"convert_to('e1:' || {alias}.idempotency_key, 'UTF8')), 'hex'), 1, 24))"
    )


def credential_fingerprint(account_ref: str) -> str:
    """``sha256:<hex>`` of an account reference ``binance_spot_demo:sha256:<hex>``."""
    return account_ref.split(":", 1)[1] if ":" in account_ref else account_ref
