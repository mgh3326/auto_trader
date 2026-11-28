"""Benzinga NewsQuantified client (hk 7188).

Official docs, read 2026-11-29:

* https://docs.benzinga.com/api-reference/newsquantified-api/get-newsquantified-data.md
  — ``GET /api/v2/newsquantified`` with ``page`` (zero-indexed), ``pagesize``
  (default and maximum 1000, most recent first), ``symbols`` (comma-separated
  filter), ``date`` / ``date_from`` / ``date_to`` (``YYYY-MM-DD``, inclusive)
  and ``updated_since``. No parameter is marked required, so a query without
  ``symbols`` is the unfiltered read ([unverified] against the live API). The
  200 body is a bare JSON array; 404 is documented as "no data available".
* https://docs.benzinga.com/api-reference/newsquantified-api/overview.md

The docs declare the key as an ``Authorization`` header. This repo's recorded
live fact is that the Benzinga key travels in the ``token`` query parameter and
the header form answers 401 (hk 6513, calendar endpoints), so the shared helper
and its query auth are used here too ([unverified] for this endpoint).

Completeness: the docs state no end-of-data marker, so a read ends only on an
**empty page** — an empty 200 array or the documented 404 ``no_data_found``
answer. A page cap reached with a non-empty last page is a failure, never an
empty window.

The caller checks the gate before constructing this client.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

from app.services.benzinga_http import (
    REDACTED,
    BenzingaContractError,
    BenzingaNoData,
    BenzingaPaginationCapExceeded,
    fetch_json,
    redact_token,
)

NEWSQUANTIFIED_PATH = "/api/v2/newsquantified"
PAGE_SIZE = 1000
DEFAULT_MAX_PAGES = 100
# A full page is 1000 records of ~100 fields, far bigger than a calendar page.
NEWSQUANTIFIED_TIMEOUT_S = 60.0


def build_params(
    *,
    page: int,
    from_date: date,
    to_date: date,
    symbols: Sequence[str] = (),
) -> dict[str, Any]:
    """Query parameters for one page (pure, no token)."""
    params: dict[str, Any] = {
        "page": page,
        "pagesize": PAGE_SIZE,
        "date_from": from_date.isoformat(),
        "date_to": to_date.isoformat(),
    }
    if symbols:
        params["symbols"] = ",".join(symbols)
    return params


def extract_rows(payload: Any) -> list[dict[str, Any]]:
    """The documented bare row array, failing closed on any other shape (pure).

    An object body — including every ``ok=false`` or ``errors`` envelope — and a
    row that is not an object (the documented 400 body is ``["Bad Request"]``)
    fail the whole page: a skipped page would read downstream as "no news".
    """
    if not isinstance(payload, list):
        raise BenzingaContractError(
            "benzinga newsquantified returned a non-array body "
            f"(path {NEWSQUANTIFIED_PATH})"
        )
    for row_index, row in enumerate(payload):
        if not isinstance(row, dict):
            raise BenzingaContractError(
                f"benzinga newsquantified row {row_index} is not an object "
                f"(path {NEWSQUANTIFIED_PATH})"
            )
    return payload


def _scrub_key(value: Any, key: str) -> Any:
    """Remove the key (and any ``token=`` echo) from a provider value (pure)."""
    if isinstance(value, str):
        if key and key in value:
            value = value.replace(key, REDACTED)
        return redact_token(value)
    if isinstance(value, dict):
        return {_scrub_key(k, key): _scrub_key(v, key) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_key(item, key) for item in value]
    return value


class BenzingaNewsQuantifiedClient:
    def __init__(
        self,
        *,
        api_key: str,
        timeout_s: float = NEWSQUANTIFIED_TIMEOUT_S,
        max_pages: int = DEFAULT_MAX_PAGES,
        client_factory: Any = None,
    ) -> None:
        self._api_key = api_key
        self._timeout_s = timeout_s
        self._max_pages = max(1, int(max_pages))
        self._client_factory = client_factory

    async def fetch_pages(
        self,
        *,
        from_date: date,
        to_date: date,
        symbols: Sequence[str] = (),
    ) -> list[list[dict[str, Any]]]:
        """Every non-empty page of ``[from_date, to_date]``, to an empty one.

        Page boundaries are kept because the timezone check is per page.
        """
        pages: list[list[dict[str, Any]]] = []
        for page in range(self._max_pages):
            params = build_params(
                page=page, from_date=from_date, to_date=to_date, symbols=symbols
            )
            params["token"] = self._api_key
            try:
                payload = await fetch_json(
                    NEWSQUANTIFIED_PATH,
                    params,
                    timeout_s=self._timeout_s,
                    client_factory=self._client_factory,
                )
            except BenzingaNoData:
                return pages
            rows = extract_rows(payload)
            if not rows:
                return pages
            pages.append([_scrub_key(row, self._api_key) for row in rows])
        raise BenzingaPaginationCapExceeded(
            f"benzinga newsquantified reached the page cap ({self._max_pages}) "
            f"with a non-empty page (path {NEWSQUANTIFIED_PATH})"
        )


__all__ = [
    "DEFAULT_MAX_PAGES",
    "NEWSQUANTIFIED_PATH",
    "NEWSQUANTIFIED_TIMEOUT_S",
    "PAGE_SIZE",
    "BenzingaNewsQuantifiedClient",
    "build_params",
    "extract_rows",
]
