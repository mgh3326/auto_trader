"""Exact values for NUMERIC bind parameters.

asyncpg encodes a Python ``float`` bound to a ``numeric`` column with
``Decimal(float)``, which stores the binary expansion of the float instead of
the decimal the provider sent: ``57.6`` is stored as
``57.60000000000000142108547152020037174224853515625``. ``repr`` gives the
shortest text that round-trips to the same float, which is the decimal text
the provider sent for every value that was exact to begin with.

Writers call :func:`numeric_bind` on every numeric column value right before
it reaches the database. Decimals, ints and strings pass through unchanged.
Real non-integer numbers from numpy (``float64``, ``float32``) are converted
through ``float()`` first: ``repr`` of a numpy scalar is ``np.float64(57.6)``,
which is not a numeric literal and would fail to parse as a Decimal.
"""

from __future__ import annotations

import numbers
from decimal import Decimal
from typing import Any


def numeric_bind(value: Any) -> Any:
    """Return ``value`` ready for a NUMERIC bind; a float becomes its shortest repr."""
    if isinstance(value, float) or (
        isinstance(value, numbers.Real) and not isinstance(value, numbers.Integral)
    ):
        return Decimal(repr(float(value)))
    return value
