"""Exact values for NUMERIC bind parameters.

asyncpg encodes a Python ``float`` bound to a ``numeric`` column with
``Decimal(float)``, which stores the binary expansion of the float instead of
the decimal the provider sent: ``57.6`` is stored as
``57.60000000000000142108547152020037174224853515625``. ``repr`` gives the
shortest text that round-trips to the same float, which is the decimal text
the provider sent for every value that was exact to begin with.

Writers call :func:`numeric_bind` on every numeric column value right before
it reaches the database. Decimals, ints and strings pass through unchanged.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any


def numeric_bind(value: Any) -> Any:
    """Return ``value`` ready for a NUMERIC bind; a float becomes its shortest repr."""
    if isinstance(value, float):
        return Decimal(repr(value))
    return value
