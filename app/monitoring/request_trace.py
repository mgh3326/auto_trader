"""Request-local HTTP and SQL timing for the API."""

import hashlib
import logging
import re
from contextvars import ContextVar
from dataclasses import dataclass
from time import perf_counter
from uuid import uuid4

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool, Pool
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = "X-Request-ID"
_VALID_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
logger = logging.getLogger(__name__)


@dataclass
class RequestTrace:
    tag: str
    connection_s: float = 0
    sql_s: float = 0
    active: bool = True


_trace: ContextVar[RequestTrace | None] = ContextVar("request_trace", default=None)


class RequestTraceMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get(REQUEST_ID_HEADER, "")
        request_id = incoming if _VALID_ID.fullmatch(incoming) else uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        tag = "at-" + hashlib.sha256(request_id.encode("ascii")).hexdigest()[:32]
        trace = RequestTrace(tag)
        token = _trace.set(trace)
        started = perf_counter()
        status = 500

        async def send_traced(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_traced)
        finally:
            trace.active = False
            _trace.reset(token)
            logger.info(
                "request route=%s status=%d total_ms=%.3f db_wait_ms=%.3f "
                "sql_ms=%.3f db_tag=%s",
                getattr(scope.get("route"), "path", "<unmatched>"),
                status,
                (perf_counter() - started) * 1000,
                trace.connection_s * 1000,
                trace.sql_s * 1000,
                tag,
            )


class _TracedPool(Pool):
    def connect(self):
        trace = _trace.get()
        if trace is None or not trace.active:
            return super().connect()
        started = perf_counter()
        try:
            return super().connect()
        finally:
            trace.connection_s += perf_counter() - started


class TracedQueuePool(_TracedPool, AsyncAdaptedQueuePool):
    pass


class TracedNullPool(_TracedPool, NullPool):
    pass


def install_sql_trace(engine: Engine) -> None:
    if engine.dialect.name == "postgresql":

        @event.listens_for(engine, "begin")
        def tag_transaction(conn):
            trace = _trace.get()
            if trace is not None and trace.active:
                # The tag is internally generated hex. SET LOCAL is a utility
                # statement and does not take a snapshot before SET TRANSACTION.
                conn.exec_driver_sql(f"SET LOCAL application_name = '{trace.tag}'")

    @event.listens_for(engine, "before_cursor_execute")
    def start_sql(conn, cursor, statement, parameters, context, executemany):
        trace = _trace.get()
        if trace is not None and trace.active:
            context.request_trace_timing = (trace, perf_counter())

    def finish_sql(context):
        timing = getattr(context, "request_trace_timing", None)
        if timing is not None:
            trace, started = timing
            trace.sql_s += perf_counter() - started

    @event.listens_for(engine, "after_cursor_execute")
    def end_sql(conn, cursor, statement, parameters, context, executemany):
        finish_sql(context)

    @event.listens_for(engine, "handle_error")
    def error_sql(exception_context):
        finish_sql(exception_context.execution_context)
