"""Closed error vocabulary for the KRX short-selling client (hk 7302).

Messages carry only these codes. They never carry the response body, provider text,
or request cookies, so a failure cannot leak content into logs.
"""

from __future__ import annotations


class KrxShortError(RuntimeError):
    """Base failure. ``code`` is fixed per class; ``detail`` is a closed local tag."""

    code: str = "unexpected"

    def __init__(self, detail: str | None = None) -> None:
        self.detail = detail
        super().__init__(self.code if detail is None else f"{self.code}:{detail}")


class KrxShortHostRefusedError(KrxShortError):
    """A URL outside the exact host and path allowlist, or a non-https URL, was refused."""

    code = "host_refused"


class KrxShortTransportError(KrxShortError):
    """Timeout, transport failure, non-200 status, or a refused redirect."""

    code = "transport"


class KrxShortMalformedError(KrxShortError):
    """Response body did not match the documented OutBlock_1 shape."""

    code = "malformed"


CLOSED_CODES = frozenset({"host_refused", "transport", "malformed", "unexpected"})
