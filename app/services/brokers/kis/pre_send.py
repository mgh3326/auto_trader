"""Pre-send live-mutation abort signal.

Dependency-free so broker transports and order orchestrators can share the
same fail-closed signal. The callback runs immediately before a real mutation
HTTP attempt and may reject freshness, validity, or market-session policy.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar

# A callback invoked immediately before each real broker mutation.
PreSendHook = Callable[[], Awaitable[None]]

# The account fields, venue, quantity and price of the prepared domestic request. Available only
# during its pre-send hook; these values must never be logged or journaled.
DOMESTIC_SEND_CONTEXT: ContextVar[
    tuple[str, str, str, str, str, str, str, str | None, str | None] | None
] = ContextVar("kis_domestic_send_context", default=None)


class PreSendFreshnessError(RuntimeError):
    """The live mutation is no longer allowed at its HTTP send boundary."""

    def __init__(self, reason_codes: tuple[str, ...]) -> None:
        self.reason_codes = tuple(reason_codes)
        super().__init__(",".join(self.reason_codes) or "pre_send_freshness")
