"""Database failures a later locked booking can retry."""

from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

# hk 6288 — database conditions a later pass can get past, besides class 08
# (connection): serialization failure, deadlock, lock not available, and a
# cancelled or timed-out statement.
_RETRYABLE_BOOKING_SQLSTATES = frozenset({"40001", "40P01", "55P03", "57014"})


def _is_retryable_database_error(exc: Exception) -> bool:
    # A pool wait timeout, or a socket failure the driver does not wrap.
    if isinstance(exc, PoolTimeoutError | OSError):
        return True
    if not isinstance(exc, DBAPIError):
        return False
    if exc.connection_invalidated:
        return True
    sqlstate = str(getattr(exc.orig, "sqlstate", None) or "")
    return sqlstate.startswith("08") or sqlstate in _RETRYABLE_BOOKING_SQLSTATES
