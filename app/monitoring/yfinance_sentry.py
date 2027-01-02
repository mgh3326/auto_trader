from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

import sentry_sdk
from curl_cffi.requests import Session


def _extract_span_path(url: Any) -> str:
    if not isinstance(url, str):
        return "/unknown"
    try:
        path = urlsplit(url).path
    except (TypeError, ValueError, AttributeError):
        return "/unknown"
    return path or "/unknown"


class SentryTracingCurlSession(Session):
    # True only on a session made by build_yfinance_tracing_session. Such a
    # session is never closed here, also not after it has been dropped.
    is_process_shared: bool = False

    def request(self, method: str, url: str, **kwargs):  # type: ignore[override]
        method_up = str(method).upper()
        path = _extract_span_path(url)

        with sentry_sdk.start_span(
            op="http.client", name=f"{method_up} {path}"
        ) as span:
            span.set_data("url", url)
            span.set_data("http.request.method", method_up)
            response = super().request(method, url, **kwargs)
            span.set_data("http.response.status_code", response.status_code)
            return response


# yfinance keeps one YfData singleton per process, and every
# yf.Ticker/download/screen(session=S) replaces its session for all threads. A
# per-call session that is closed on exit therefore breaks concurrent calls with
# SessionClosed. So the process has one session and callers do not close it.
_shared_session: SentryTracingCurlSession | None = None
_shared_session_lock = threading.Lock()


def build_yfinance_tracing_session() -> Session:
    """Return the process-wide traced session, making it on first use.

    All threads share it; curl_cffi keeps one curl handle per thread. A shared
    session found closed is replaced.
    """
    global _shared_session
    with _shared_session_lock:
        session = _shared_session
        # curl_cffi has no public "closed" property.
        if session is None or getattr(session, "_closed", False):
            session = SentryTracingCurlSession(impersonate="chrome")
            session.is_process_shared = True
            _shared_session = session
        return session


def drop_shared_yfinance_session() -> None:
    """Forget the shared session so that the next build makes a new one.

    The dropped session is not closed, because another thread may be in a
    request on it. It is freed when its last user lets it go.
    """
    global _shared_session
    with _shared_session_lock:
        _shared_session = None


def close_yfinance_session(session: Any) -> None:
    """Close a yfinance HTTP session, unless it is a process-shared one."""
    if getattr(session, "is_process_shared", False) is True:
        return
    close = getattr(session, "close", None)
    if callable(close):
        close()


@contextmanager
def yfinance_tracing_session() -> Iterator[Session]:
    """Yield the shared traced session; leaving the block does not close it."""
    yield build_yfinance_tracing_session()


__all__ = [
    "SentryTracingCurlSession",
    "build_yfinance_tracing_session",
    "close_yfinance_session",
    "drop_shared_yfinance_session",
    "yfinance_tracing_session",
]
