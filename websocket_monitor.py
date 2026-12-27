#!/usr/bin/env python3
"""
Unified WebSocket Monitor

Upbit/KIS 체결 WebSocket을 통합하여 TradeNotifier(Discord/Telegram)로 체결 알림을 전송합니다.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import signal
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.core.logging_config import configure_dependency_log_levels
from app.monitoring.sentry import capture_exception, init_sentry
from app.monitoring.trade_notifier import get_trade_notifier
from app.schemas.execution_ledger import ExecutionLedgerUpsert
from app.services.execution_ledger.fill_ingest import (
    DownstreamHooks,
    run_post_upsert_downstream,
)
from app.services.execution_ledger.fill_ingest import (
    project_upbit_proposal_fill as shared_project_upbit_proposal_fill,
)
from app.services.execution_ledger.fill_ingest import (
    send_fill_notification as shared_send_fill_notification,
)
from app.services.execution_ledger.fill_sinks import (
    SINK_MODE_HTTP,
    SinkContext,
    build_ledger_fill_sink,
)
from app.services.execution_ledger.normalizers import _redact_sensitive_keys
from app.services.execution_ledger.repository import (
    ExecutionLedgerRepository,
    UpsertStatus,
)
from app.services.fill_enrichment import fetch_fill_enrichment
from app.services.fill_notification import (
    FillOrder,
    normalize_kis_fill,
    normalize_upbit_fill,
)
from app.services.kis_websocket import KISAppKeyInUseError, KISExecutionWebSocket
from app.services.order_proposals import OrderProposalsService
from app.services.upbit_websocket import UpbitMyOrderWebSocket

if TYPE_CHECKING:
    from app.services.upbit_fill_booking import UpbitFillBookingRunner

logger = logging.getLogger(__name__)
VALID_MONITOR_MODES = {"upbit", "kis", "both"}

# Default heartbeat configuration
DEFAULT_HEARTBEAT_PATH = "/tmp/websocket_monitor_heartbeat.json"
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 5.0
DEFAULT_HEALTH_LOG_INTERVAL_SECONDS = 300.0
DEFAULT_RECONNECT_DELAY_SECONDS = 5.0
DEFAULT_KIS_APPKEY_IN_USE_BACKOFF_SECONDS = 1800.0
# An Upbit outage episode is logged as ERROR once it has lasted longer than this.
DEFAULT_UPBIT_OUTAGE_ERROR_THRESHOLD_SECONDS = 15 * 60.0


class UnifiedWebSocketMonitor:
    """
    통합 WebSocket 모니터

    Upbit/KIS 체결 이벤트를 수신하여 TradeNotifier(Discord/Telegram)로 체결 알림을 전송합니다.
    """

    def __init__(
        self,
        mode: str = "both",
        *,
        upbit_outage_error_threshold_seconds: float = (
            DEFAULT_UPBIT_OUTAGE_ERROR_THRESHOLD_SECONDS
        ),
        clock: Callable[[], float] = time.monotonic,
    ):
        if mode not in VALID_MONITOR_MODES:
            raise ValueError(
                f"Invalid mode '{mode}'. Expected one of: {sorted(VALID_MONITOR_MODES)}"
            )
        self._clock = clock
        self._upbit_outage_error_threshold_seconds = (
            upbit_outage_error_threshold_seconds
        )
        self._upbit_outage_started_at: float | None = None
        self._upbit_outage_failed_cycles = 0
        self._upbit_outage_error_logged = False

        self.mode = mode
        self.is_running = False
        self.upbit_ws: UpbitMyOrderWebSocket | None = None
        self.kis_ws: KISExecutionWebSocket | None = None
        self._health_log_interval_seconds = float(
            os.environ.get(
                "WS_MONITOR_HEALTH_LOG_INTERVAL_SECONDS",
                str(DEFAULT_HEALTH_LOG_INTERVAL_SECONDS),
            )
        )
        self._next_health_log_at = 0.0
        self._started_at_monotonic: float | None = None
        self.fills_forwarded = 0
        self.last_agent_success_at: str | None = None
        self.upbit_messages_received = 0
        self.upbit_execution_events_received = 0
        self.upbit_last_message_at: str | None = None
        self.upbit_last_execution_at: str | None = None
        self._kis_messages_received_closed = 0
        self._kis_execution_events_received_closed = 0
        self._kis_last_message_at_closed: str | None = None
        self._kis_last_execution_at_closed: str | None = None
        self._kis_last_pingpong_at_closed: str | None = None
        self._setup_signal_handlers()

        # Heartbeat configuration from environment
        self._heartbeat_path = os.environ.get(
            "WS_MONITOR_HEARTBEAT_PATH", DEFAULT_HEARTBEAT_PATH
        )
        self._heartbeat_interval_seconds = float(
            os.environ.get(
                "WS_MONITOR_HEARTBEAT_INTERVAL_SECONDS",
                str(DEFAULT_HEARTBEAT_INTERVAL_SECONDS),
            )
        )
        self._reconnect_delay_seconds = float(
            os.environ.get(
                "WS_MONITOR_RECONNECT_DELAY_SECONDS",
                str(DEFAULT_RECONNECT_DELAY_SECONDS),
            )
        )
        self._kis_appkey_in_use_backoff_seconds = float(
            os.environ.get(
                "WS_MONITOR_KIS_APPKEY_IN_USE_BACKOFF_SECONDS",
                str(DEFAULT_KIS_APPKEY_IN_USE_BACKOFF_SECONDS),
            )
        )
        self._last_heartbeat_at = 0.0

        # fillwire P0 — ledger sink switch (``WS_LEDGER_SINK``). ``db`` is the
        # default and keeps the pre-existing direct write; ``http`` posts the
        # same normalized upsert to the localhost ingest API, which then owns
        # the shared downstream work so it never runs twice.
        self._ledger_sink = build_ledger_fill_sink(settings)
        self._ledger_sink_owns_downstream = self._ledger_sink.mode == SINK_MODE_HTTP

        # hk 11171 — book a finished Upbit order right away. Imported only when
        # switched on, so a switched-off monitor never loads the reconcile kernel.
        self._fill_booking: UpbitFillBookingRunner | None = None
        if (
            mode in {"upbit", "both"}
            and settings.UPBIT_LIVE_AUTO_RECONCILE_ENABLED is True
        ):
            from app.services import upbit_fill_booking

            self._fill_booking = upbit_fill_booking.UpbitFillBookingRunner()

    def _setup_signal_handlers(self):
        """SIGINT/SIGTERM 시그널 핸들러 설정"""
        signal.signal(signal.SIGINT, self._handle_signal)
        signal.signal(signal.SIGTERM, self._handle_signal)
        logger.info("Signal handlers installed (SIGINT, SIGTERM)")

    def _handle_signal(self, signum: int, frame: Any) -> None:
        """시그널 수신 시 graceful shutdown"""
        sig_name = signal.Signals(signum).name
        logger.info(f"Received signal {sig_name} ({signum}), initiating shutdown...")
        self.is_running = False

    def _write_heartbeat(self, is_running: bool | None = None) -> None:
        """
        Write heartbeat file atomically.

        Args:
            is_running: Override for is_running status. If None, uses self.is_running.
        """
        if is_running is None:
            is_running = self.is_running

        upbit_enabled = self.mode in {"upbit", "both"}
        kis_enabled = self.mode in {"kis", "both"}

        upbit_connected: bool | str = (
            bool(self.upbit_ws and self.upbit_ws.is_connected)
            if upbit_enabled
            else "n/a"
        )
        kis_connected: bool | str = (
            bool(self.kis_ws and self.kis_ws.is_connected) if kis_enabled else "n/a"
        )

        data = {
            "updated_at_unix": time.time(),
            "mode": self.mode,
            "is_running": is_running,
            "upbit_connected": upbit_connected,
            "kis_connected": kis_connected,
            # Ledger sink observability. Counters only — never the token, the
            # ingest URL credentials, or any payload.
            "ledger_sink": self._ledger_sink_stats(),
        }

        # Atomic write: write to temp file, then rename
        heartbeat_path = Path(self._heartbeat_path)
        heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = heartbeat_path.with_suffix(".tmp")

        try:
            with open(temp_path, "w") as f:
                json.dump(data, f)
            temp_path.replace(heartbeat_path)
        except OSError as e:
            logger.warning("Failed to write heartbeat file: %s", e)

    async def _on_upbit_order(self, order_data: dict[str, Any]) -> None:
        """Handle one Upbit event, then hand a finished order to fill booking."""
        try:
            await self._handle_upbit_order(order_data)
        finally:
            self._submit_fill_booking(order_data)

    def _submit_fill_booking(self, order_data: dict[str, Any]) -> None:
        if self._fill_booking is None:
            return
        if str(order_data.get("state") or "") in {"done", "cancel"}:
            self._fill_booking.submit(str(order_data.get("uuid") or "").strip())

    async def _handle_upbit_order(self, order_data: dict[str, Any]) -> None:
        """
        Upbit 주문/체결 이벤트 처리

        state가 ``trade`` 또는 ``done``인 체결을 처리합니다.
        """
        received_at = datetime.now(UTC).isoformat()
        self.upbit_messages_received += 1
        self.upbit_last_message_at = received_at
        state = str(order_data.get("state") or "")
        if state not in {"trade", "done"}:
            logger.debug(f"Upbit non-trade state ignored: {state}")
            return
        self.upbit_execution_events_received += 1
        self.upbit_last_execution_at = received_at

        try:
            if state == "done":
                # ``done`` carries order-level cumulative executed_volume, not
                # a new trade delta. The preceding ``trade`` event owns the
                # execution-ledger row; terminal evidence only closes the rung.
                if not await self._has_committed_upbit_execution_fill(order_data):
                    logger.warning(
                        "Upbit terminal projection skipped without committed fill: "
                        "order_id=%s",
                        order_data.get("uuid"),
                    )
                    return
                await self._project_upbit_proposal_fill(order_data)
                logger.info(
                    "Upbit terminal fill evidence processed: order_id=%s",
                    order_data.get("uuid"),
                )
                return
            fill_order = normalize_upbit_fill(order_data)
            upsert_status = await self._record_execution_ledger_fill(
                order_data,
                fill_order,
                broker="upbit",
                correlation_id=str(order_data.get("uuid") or "n/a"),
            )
            if not self._sink_owns_downstream():
                await run_post_upsert_downstream(
                    broker="upbit",
                    upsert_status=upsert_status,
                    fill_order=fill_order,
                    raw_event=order_data,
                    correlation_id=str(order_data.get("uuid") or "n/a"),
                    hooks=self._downstream_hooks(),
                    account_mode=self._ledger_account_mode("upbit"),
                )
            logger.info(
                f"Upbit fill processed: {fill_order.symbol} {fill_order.side} "
                f"{fill_order.filled_qty}@{fill_order.filled_price}"
            )
        except Exception as e:
            logger.error(f"Upbit fill processing error: {e}", exc_info=True)

    async def _has_committed_upbit_execution_fill(
        self, order_data: dict[str, Any]
    ) -> bool:
        """Check the durable ledger before applying cumulative terminal evidence."""
        broker_order_id = str(order_data.get("uuid") or "").strip()
        if not broker_order_id:
            return False
        venue = str(order_data.get("venue") or "upbit_krw")
        async with AsyncSessionLocal() as db:
            return await ExecutionLedgerRepository(db).has_fill_for_order(
                broker="upbit",
                account_mode="live",
                venue=venue,
                broker_order_id=broker_order_id,
            )

    def _ledger_sink_stats(self) -> dict[str, Any]:
        """Sink mode + counters for heartbeat/health. Secret-free by construction."""
        try:
            return dict(self._ledger_sink.stats())
        except Exception:  # noqa: BLE001 - observability must never break the tap
            logger.warning("Failed to read ledger sink stats", exc_info=True)
            return {"mode": getattr(self._ledger_sink, "mode", "unknown")}

    def _sink_owns_downstream(self) -> bool:
        """Whether the sink — not this monitor — will run the downstream work.

        Only the HTTP sink ever owns it, and only when a fill actually reaches
        a sink. With ``EXECUTION_LEDGER_COMMIT_ENABLED`` off,
        ``_record_execution_ledger_fill`` returns before consulting any sink, so
        the monitor keeps owning the notification exactly as it did before the
        sink switch existed — otherwise a gate-off process would go silent.
        """
        return self._ledger_sink_owns_downstream and bool(
            settings.EXECUTION_LEDGER_COMMIT_ENABLED
        )

    def _downstream_hooks(self) -> DownstreamHooks:
        """Bind the shared post-upsert orchestration to this monitor.

        Resolved per event on purpose, so a replaced instance attribute (the
        long-standing test seam) is what actually runs.
        """
        return DownstreamHooks(
            project_upbit_proposal_fill=self._project_upbit_proposal_fill,
            send_fill_notification=self._send_fill_notification,
        )

    async def _project_upbit_proposal_fill(self, order_data: dict[str, Any]) -> bool:
        """Best-effort projection of committed Upbit evidence into one rung.

        The implementation is shared with the HTTP ingest route; the monitor's
        own module-level session/service names are passed through so this
        process keeps its existing wiring and patch points.
        """
        return await shared_project_upbit_proposal_fill(
            order_data,
            session_factory=AsyncSessionLocal,
            proposals_service_cls=OrderProposalsService,
        )

    async def _on_kis_execution(self, event: dict[str, Any]) -> None:
        """
        KIS 체결 이벤트 처리

        파서 결과를 베스트에포트 정규화하여 알림 전송합니다.
        """
        try:
            if not self._is_valid_kis_fill_event(event):
                return
            fill_order = normalize_kis_fill(event)
            correlation_id = str(event.get("correlation_id") or "n/a")
            logger.info(
                "KIS fill detected: correlation_id=%s symbol=%s side=%s filled_qty=%s filled_price=%s",
                correlation_id,
                fill_order.symbol,
                fill_order.side,
                fill_order.filled_qty,
                fill_order.filled_price,
            )
            upsert_status = await self._record_execution_ledger_fill(
                event,
                fill_order,
                broker="kis",
                correlation_id=correlation_id,
            )
            if not self._sink_owns_downstream():
                await run_post_upsert_downstream(
                    broker="kis",
                    upsert_status=upsert_status,
                    fill_order=fill_order,
                    raw_event=event,
                    correlation_id=correlation_id,
                    hooks=self._downstream_hooks(),
                    account_mode=self._ledger_account_mode("kis"),
                )
            logger.info(
                f"KIS fill processed: {fill_order.symbol} {fill_order.side} "
                f"{fill_order.filled_qty}@{fill_order.filled_price}"
            )
        except Exception as e:
            logger.error(f"KIS fill processing error: {e}", exc_info=True)

    def _is_valid_kis_fill_event(self, event: dict[str, Any]) -> bool:
        market = str(event.get("market", "")).strip().lower()
        if market != "kr":
            return True

        fill_yn = str(event.get("fill_yn") or event.get("cntg_yn") or "").strip()
        if fill_yn != "2":
            logger.debug(
                "Skip KIS domestic notification due to fill_yn: symbol=%s fill_yn=%s",
                event.get("symbol"),
                fill_yn or "<missing>",
            )
            return False

        filled_price = self._to_float(event.get("filled_price"))
        filled_qty = self._to_float(event.get("filled_qty"))
        if filled_price <= 0 or filled_qty <= 0:
            logger.error(
                "Invalid KIS domestic fill values: symbol=%s market=%s filled_price=%s filled_qty=%s fill_yn=%s",
                event.get("symbol"),
                event.get("market"),
                event.get("filled_price"),
                event.get("filled_qty"),
                fill_yn,
            )
            return False
        return True

    @staticmethod
    def _to_float(value: Any) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _ledger_symbol(order: FillOrder) -> str:
        symbol = order.symbol.strip().upper()
        if order.market_type == "crypto":
            for prefix in ("KRW-", "USDT-"):
                if symbol.startswith(prefix):
                    return symbol[len(prefix) :]
        return symbol

    @staticmethod
    def _ledger_side(order: FillOrder) -> str:
        return "sell" if order.side in {"ask", "sell"} else "buy"

    @staticmethod
    def _ledger_instrument_type(order: FillOrder) -> str:
        if order.market_type == "us":
            return "equity_us"
        if order.market_type == "crypto":
            return "crypto"
        return "equity_kr"

    @staticmethod
    def _ledger_fill_seq(event: dict[str, Any], order: FillOrder) -> int:
        for key in ("fill_seq", "ccld_seq", "ccld_seq_no", "trade_seq"):
            value = event.get(key)
            if value not in (None, ""):
                try:
                    return int(value)
                except (TypeError, ValueError):
                    pass
        seed = "|".join(
            str(part or "")
            for part in (
                event.get("trade_uuid"),
                event.get("trade_id"),
                event.get("uuid"),
                order.order_id,
                order.symbol,
                order.filled_at,
                order.filled_qty,
                order.filled_price,
            )
        )
        return int(hashlib.sha256(seed.encode()).hexdigest()[:8], 16) & 2_147_483_647

    @staticmethod
    def _ledger_account_mode(broker: str) -> str:
        """The account mode the fill is recorded under (shared with the ledger row)."""
        return "mock" if broker == "kis" and settings.kis_ws_is_mock else "live"

    async def _record_execution_ledger_fill(
        self,
        event: dict[str, Any],
        order: FillOrder,
        *,
        broker: str,
        correlation_id: str | None = None,
    ) -> UpsertStatus | None:
        """Durably upsert one websocket fill before downstream notification.

        The existing execution-ledger commit flag is the explicit activation gate;
        when disabled we preserve notification behavior and avoid surprise writes.
        """
        if not settings.EXECUTION_LEDGER_COMMIT_ENABLED:
            logger.info(
                "Execution ledger websocket insert skipped: commit flag disabled symbol=%s broker=%s",
                order.symbol,
                broker,
            )
            return None

        currency = order.currency or ("USD" if order.market_type == "us" else "KRW")
        venue = str(
            event.get("venue")
            or event.get("ovrs_excg_cd")
            or event.get("excg_cd")
            or ("upbit_krw" if broker == "upbit" else "krx")
        )
        broker_order_id = str(
            order.order_id or correlation_id or event.get("order_id") or ""
        )
        if not broker_order_id:
            broker_order_id = f"websocket-{self._ledger_fill_seq(event, order)}"

        time_keys = (
            ["trade_timestamp", "trade_time", "filled_at", "created_at", "timestamp"]
            if broker == "upbit"
            else ["filled_at", "timestamp", "exec_time", "ord_tmd", "ccld_time"]
        )
        time_key = next(
            (key for key in time_keys if event.get(key) not in (None, "")), None
        )
        if time_key is None:
            time_basis = "observed_at"
        elif time_key in {"ord_tmd", "created_at"}:
            time_basis = "broker_order_time"
        elif time_key in {
            "exec_time",
            "ccld_time",
            "trade_timestamp",
            "trade_time",
            "filled_at",
        }:
            time_basis = "broker_fill_time"
        else:
            time_basis = None
        if time_key is not None:
            time_value = str(event[time_key]).strip()
            if len(time_value) == 6 and time_value.isdigit():
                time_basis = None

        fill = ExecutionLedgerUpsert(
            broker=broker,  # type: ignore[arg-type]
            account_mode=self._ledger_account_mode(broker),
            venue=venue,
            instrument_type=self._ledger_instrument_type(order),  # type: ignore[arg-type]
            symbol=self._ledger_symbol(order),
            raw_symbol=order.symbol,
            side=self._ledger_side(order),  # type: ignore[arg-type]
            broker_order_id=broker_order_id,
            fill_seq=self._ledger_fill_seq(event, order),
            filled_qty=Decimal(str(order.filled_qty)),
            filled_price=Decimal(str(order.filled_price)),
            filled_notional=Decimal(str(order.filled_amount))
            if order.filled_amount
            else None,
            fee_amount=None,
            fee_basis="not_provided",
            filled_at_basis=time_basis,
            fee_currency=currency,
            filled_at=order.filled_at,  # type: ignore[arg-type]
            currency=currency,  # type: ignore[arg-type]
            correlation_id=correlation_id,
            source="websocket",
            raw_payload_json=_redact_sensitive_keys(event),
        )
        # Both sinks receive this identical normalized upsert; only the
        # transport differs. In ``http`` mode the API server owns the shared
        # downstream work, so the caller must not run it again.
        status = await self._ledger_sink.deliver(
            fill,
            SinkContext(
                broker=broker,
                fill_order=order,
                raw_event=event,
                correlation_id=correlation_id,
                account_mode=fill.account_mode,
                hooks=self._downstream_hooks(),
                session_factory=AsyncSessionLocal,
                repository_cls=ExecutionLedgerRepository,
            ),
        )
        if status is None:
            logger.warning(
                "Execution ledger fill queued for retry by the %s sink: broker=%s "
                "symbol=%s order_id=%s fill_seq=%s",
                self._ledger_sink.mode,
                broker,
                fill.symbol,
                fill.broker_order_id,
                fill.fill_seq,
            )
        return status

    async def _send_fill_notification(
        self,
        order: FillOrder,
        *,
        correlation_id: str | None = None,
        proposal_rung_fill: bool = False,
    ) -> None:
        """체결 알림: 통화 임계 → best-effort 보강 → TradeNotifier (fire-and-forget).

        Delegates to the shared implementation (also used by the HTTP ingest
        route) and keeps the monitor-local forwarded-fill counters here.
        """
        delivered = await shared_send_fill_notification(
            order,
            correlation_id=correlation_id,
            proposal_rung_fill=proposal_rung_fill,
            notifier_factory=get_trade_notifier,
            enrichment_fetcher=fetch_fill_enrichment,
        )
        if delivered:
            self.fills_forwarded += 1
            self.last_agent_success_at = datetime.now(UTC).isoformat()

    def _record_upbit_connect_failure(self, error: Exception) -> None:
        """Track one failed supervisor cycle and log it for its outage episode.

        An episode starts at the first failure after the last successful connect
        (or after startup). Failures stay WARNING until the episode has lasted
        longer than the threshold; the first failure past it logs exactly one
        ERROR for that episode.
        """
        now = self._clock()
        if self._upbit_outage_started_at is None:
            self._upbit_outage_started_at = now
            self._upbit_outage_failed_cycles = 0
            self._upbit_outage_error_logged = False
        self._upbit_outage_failed_cycles += 1
        outage_seconds = now - self._upbit_outage_started_at
        if (
            outage_seconds > self._upbit_outage_error_threshold_seconds
            and not self._upbit_outage_error_logged
        ):
            self._upbit_outage_error_logged = True
            logger.error(
                "Upbit WebSocket outage exceeded %.0fs: %.0fs, %d failed cycles, "
                "last error %s: %s",
                self._upbit_outage_error_threshold_seconds,
                outage_seconds,
                self._upbit_outage_failed_cycles,
                type(error).__name__,
                error,
                exc_info=error,
            )
        else:
            logger.warning(
                "Upbit WebSocket error (outage %.0fs, %d failed cycles): %s: %s",
                outage_seconds,
                self._upbit_outage_failed_cycles,
                type(error).__name__,
                error,
            )

    def _on_upbit_connected(self) -> None:
        """Called by the Upbit client once a subscription is live."""
        self._record_upbit_connected()

    def _record_upbit_connected(self) -> None:
        """Close the open outage episode, if any, with one INFO line."""
        if self._upbit_outage_started_at is None:
            return
        logger.info(
            "Upbit WebSocket recovered after %.0fs outage (%d failed cycles)",
            self._clock() - self._upbit_outage_started_at,
            self._upbit_outage_failed_cycles,
        )
        self._upbit_outage_started_at = None
        self._upbit_outage_failed_cycles = 0
        self._upbit_outage_error_logged = False

    async def _start_upbit_supervisor(self) -> None:
        """
        Upbit WebSocket supervisor loop with auto-reconnect.

        When connection closes and is_running=True, reconnects after delay.
        Only exits when is_running=False (stop signal).
        """
        while self.is_running:
            try:
                self.upbit_ws = UpbitMyOrderWebSocket(
                    on_order_callback=self._on_upbit_order,
                    verify_ssl=True,
                    on_connected=self._on_upbit_connected,
                )
                logger.info("Connecting to Upbit WebSocket...")
                await self.upbit_ws.connect_and_subscribe()
                if self.upbit_ws.is_connected is not True:
                    raise RuntimeError("Upbit WebSocket connection not established")
                logger.info("Upbit WebSocket connected")

                # Connection closed normally - check if we should reconnect
                if self.is_running:
                    logger.warning(
                        "Upbit WebSocket connection closed, reconnecting in %.1fs...",
                        self._reconnect_delay_seconds,
                    )
                    await asyncio.sleep(self._reconnect_delay_seconds)
                else:
                    logger.info("Upbit WebSocket exiting (stop signal)")
                    break
            except Exception as e:
                self._record_upbit_connect_failure(e)
                if self.is_running:
                    logger.info(
                        "Reconnecting Upbit in %.1fs...", self._reconnect_delay_seconds
                    )
                    await asyncio.sleep(self._reconnect_delay_seconds)
                else:
                    raise

    async def _start_kis_supervisor(self) -> None:
        """
        KIS WebSocket supervisor loop with auto-reconnect.

        When connection closes and is_running=True, reconnects after delay.
        Only exits when is_running=False (stop signal).
        """
        while self.is_running:
            try:
                self.kis_ws = KISExecutionWebSocket(
                    on_execution=cast(
                        Callable[[dict[str, Any]], None],
                        self._on_kis_execution,
                    ),
                    mock_mode=settings.kis_ws_is_mock,
                )
                self.kis_ws.is_running = True
                logger.info("Connecting to KIS WebSocket...")
                await self.kis_ws.connect_and_subscribe()
                await self.kis_ws.listen()

                # listen() returned - connection closed
                if self.is_running:
                    self._fold_kis_socket_stats(self.kis_ws)
                    self.kis_ws = None
                    logger.warning(
                        "KIS WebSocket connection closed, reconnecting in %.1fs...",
                        self._reconnect_delay_seconds,
                    )
                    await asyncio.sleep(self._reconnect_delay_seconds)
                else:
                    logger.info("KIS WebSocket exiting (stop signal)")
                    break
            except KISAppKeyInUseError as e:
                logger.error(
                    "KIS WebSocket appkey is already in use; keeping this single "
                    "monitor alive but pausing reconnects for %.1fs to avoid "
                    "approval-key churn: %s",
                    self._kis_appkey_in_use_backoff_seconds,
                    e,
                )
                if self.is_running:
                    self._fold_kis_socket_stats(self.kis_ws)
                    self.kis_ws = None
                    await asyncio.sleep(self._kis_appkey_in_use_backoff_seconds)
                else:
                    raise
            except Exception as e:
                logger.error("KIS WebSocket error: %s", e, exc_info=True)
                if self.is_running:
                    self._fold_kis_socket_stats(self.kis_ws)
                    self.kis_ws = None
                    logger.info(
                        "Reconnecting KIS in %.1fs...", self._reconnect_delay_seconds
                    )
                    await asyncio.sleep(self._reconnect_delay_seconds)
                else:
                    raise

    async def _start_upbit(self) -> None:
        """Upbit WebSocket 시작 (supervisor wrapper)."""
        await self._start_upbit_supervisor()

    async def _start_kis(self) -> None:
        """KIS WebSocket 시작 (supervisor wrapper)."""
        await self._start_kis_supervisor()

    def _log_health_status(self, *, force: bool = False) -> None:
        now = asyncio.get_running_loop().time()
        if not force and now < self._next_health_log_at:
            return

        self._next_health_log_at = now + self._health_log_interval_seconds

        upbit_enabled = self.mode in {"upbit", "both"}
        kis_enabled = self.mode in {"kis", "both"}
        upbit_connected: bool | str = (
            bool(self.upbit_ws and self.upbit_ws.is_connected)
            if upbit_enabled
            else "n/a"
        )
        kis_connected: bool | str = (
            bool(self.kis_ws and self.kis_ws.is_connected) if kis_enabled else "n/a"
        )
        enabled_states: list[bool] = []
        if upbit_enabled:
            enabled_states.append(bool(upbit_connected))
        if kis_enabled:
            enabled_states.append(bool(kis_connected))
        connected = all(enabled_states) if enabled_states else False
        uptime = 0.0
        if self._started_at_monotonic is not None:
            uptime = round(now - self._started_at_monotonic, 1)
        runtime_snapshot = self._current_runtime_stats_snapshot()
        logger.info(
            "Unified WebSocket health: mode=%s connected=%s uptime=%s "
            "upbit_connected=%s kis_connected=%s "
            "messages_received=%s execution_events_received=%s fills_forwarded=%s "
            "last_message_at=%s last_execution_at=%s last_pingpong_at=%s "
            "last_agent_success_at=%s ledger_sink=%s",
            self.mode,
            connected,
            uptime,
            upbit_connected,
            kis_connected,
            runtime_snapshot["messages_received"],
            runtime_snapshot["execution_events_received"],
            self.fills_forwarded,
            runtime_snapshot["last_message_at"],
            runtime_snapshot["last_execution_at"],
            runtime_snapshot["last_pingpong_at"],
            self.last_agent_success_at,
            self._ledger_sink_stats(),
        )

    async def start(self) -> None:
        """통합 모니터링 시작"""
        logger.info("Starting Unified WebSocket Monitor (mode=%s)...", self.mode)
        self.is_running = True
        self._started_at_monotonic = asyncio.get_running_loop().time()

        # Write initial heartbeat
        self._write_heartbeat()

        task_map: dict[str, asyncio.Task[Any]] = {}
        if self.mode in {"upbit", "both"}:
            task_map["upbit"] = asyncio.create_task(
                self._start_upbit(), name="upbit-websocket"
            )
        if self.mode in {"kis", "both"}:
            task_map["kis"] = asyncio.create_task(
                self._start_kis(), name="kis-websocket"
            )

        if not task_map:
            raise RuntimeError(f"No websocket task selected for mode={self.mode}")

        failure: RuntimeError | None = None

        try:
            while self.is_running:
                done, _ = await asyncio.wait(
                    set(task_map.values()),
                    timeout=self._heartbeat_interval_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )

                # Update heartbeat periodically
                self._write_heartbeat()

                if not done:
                    self._log_health_status()
                    continue

                for name, task in task_map.items():
                    if task not in done:
                        continue

                    if task.cancelled():
                        failure = RuntimeError(
                            f"{name} task was cancelled unexpectedly"
                        )
                        logger.error("%s task cancelled unexpectedly", name)
                    else:
                        exc = task.exception()
                        if exc:
                            failure = RuntimeError(f"{name} task failed: {exc}")
                            logger.error("%s task failed: %s", name, exc, exc_info=exc)
                        else:
                            # Task completed normally - supervisor exited
                            # This means stop was requested, which is fine
                            if self.is_running:
                                failure = RuntimeError(
                                    f"{name} supervisor exited unexpectedly"
                                )
                                logger.error("%s supervisor exited unexpectedly", name)

                    if failure:
                        self.is_running = False
                        break
        except asyncio.CancelledError:
            logger.info("Main loop cancelled")
            raise
        finally:
            for task in task_map.values():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:  # NOSONAR python:S7497 — cleanup loop, cancellation already handled by task.cancel()
                    pass
                except Exception as exc:
                    logger.debug("Child task cleanup ignored error: %s", exc)

            self._log_health_status(force=True)
            self._write_heartbeat(is_running=False)

        if failure is not None:
            raise failure

    async def stop(self) -> None:
        """통합 모니터링 정지"""
        logger.info("Stopping Unified WebSocket Monitor...")
        self.is_running = False

        # Drain any fill still parked in the sink's retry queue before the
        # process goes away — a queued fill must never be lost to shutdown.
        try:
            await self._ledger_sink.flush()
        except Exception as e:
            logger.error(
                "Failed to flush the ledger sink on stop: %s", e, exc_info=True
            )

        if self._fill_booking is not None:
            try:
                await self._fill_booking.close()
            except Exception as e:
                logger.error(
                    "Failed to close Upbit fill booking on stop: %s", e, exc_info=True
                )

        # Write heartbeat to indicate stopped
        self._write_heartbeat(is_running=False)

        if self.upbit_ws:
            try:
                await self.upbit_ws.disconnect()
            except Exception as e:
                logger.warning(f"Failed to stop Upbit WebSocket cleanly: {e}")

        if self.kis_ws:
            try:
                self._fold_kis_socket_stats(self.kis_ws)
                await self.kis_ws.stop()
            except Exception as e:
                logger.warning(f"Failed to stop KIS WebSocket cleanly: {e}")

        logger.info("Unified WebSocket Monitor stopped")

    @staticmethod
    def _latest_timestamp(*timestamps: str | None) -> str | None:
        values = [timestamp for timestamp in timestamps if timestamp]
        return max(values) if values else None

    @staticmethod
    def _read_kis_socket_stats(
        websocket: KISExecutionWebSocket | Any | None,
    ) -> dict[str, int | str | None]:
        if websocket is None:
            return {
                "messages_received": 0,
                "execution_events_received": 0,
                "last_message_at": None,
                "last_execution_at": None,
                "last_pingpong_at": None,
            }
        snapshot_reader = getattr(websocket, "get_runtime_snapshot", None)
        if callable(snapshot_reader):
            snapshot = snapshot_reader()
            if isinstance(snapshot, dict):
                return snapshot
        return {
            "messages_received": int(getattr(websocket, "messages_received", 0) or 0),
            "execution_events_received": int(
                getattr(websocket, "execution_events_received", 0) or 0
            ),
            "last_message_at": getattr(websocket, "last_message_at", None),
            "last_execution_at": getattr(websocket, "last_execution_at", None),
            "last_pingpong_at": getattr(websocket, "last_pingpong_at", None),
        }

    def _fold_kis_socket_stats(
        self, websocket: KISExecutionWebSocket | Any | None
    ) -> None:
        snapshot = self._read_kis_socket_stats(websocket)
        self._kis_messages_received_closed += int(snapshot["messages_received"] or 0)
        self._kis_execution_events_received_closed += int(
            snapshot["execution_events_received"] or 0
        )
        self._kis_last_message_at_closed = self._latest_timestamp(
            self._kis_last_message_at_closed,
            snapshot["last_message_at"]
            if isinstance(snapshot["last_message_at"], str)
            else None,
        )
        self._kis_last_execution_at_closed = self._latest_timestamp(
            self._kis_last_execution_at_closed,
            snapshot["last_execution_at"]
            if isinstance(snapshot["last_execution_at"], str)
            else None,
        )
        self._kis_last_pingpong_at_closed = self._latest_timestamp(
            self._kis_last_pingpong_at_closed,
            snapshot["last_pingpong_at"]
            if isinstance(snapshot["last_pingpong_at"], str)
            else None,
        )

    def _current_kis_stats_snapshot(self) -> dict[str, int | str | None]:
        current_snapshot = self._read_kis_socket_stats(self.kis_ws)
        return {
            "messages_received": self._kis_messages_received_closed
            + int(current_snapshot["messages_received"] or 0),
            "execution_events_received": self._kis_execution_events_received_closed
            + int(current_snapshot["execution_events_received"] or 0),
            "last_message_at": self._latest_timestamp(
                self._kis_last_message_at_closed,
                current_snapshot["last_message_at"]
                if isinstance(current_snapshot["last_message_at"], str)
                else None,
            ),
            "last_execution_at": self._latest_timestamp(
                self._kis_last_execution_at_closed,
                current_snapshot["last_execution_at"]
                if isinstance(current_snapshot["last_execution_at"], str)
                else None,
            ),
            "last_pingpong_at": self._latest_timestamp(
                self._kis_last_pingpong_at_closed,
                current_snapshot["last_pingpong_at"]
                if isinstance(current_snapshot["last_pingpong_at"], str)
                else None,
            ),
        }

    def _current_runtime_stats_snapshot(self) -> dict[str, int | str | None]:
        kis_snapshot = self._current_kis_stats_snapshot()
        upbit_enabled = self.mode in {"upbit", "both"}
        kis_enabled = self.mode in {"kis", "both"}
        return {
            "messages_received": (self.upbit_messages_received if upbit_enabled else 0)
            + (int(kis_snapshot["messages_received"] or 0) if kis_enabled else 0),
            "execution_events_received": (
                self.upbit_execution_events_received if upbit_enabled else 0
            )
            + (
                int(kis_snapshot["execution_events_received"] or 0)
                if kis_enabled
                else 0
            ),
            "last_message_at": self._latest_timestamp(
                self.upbit_last_message_at if upbit_enabled else None,
                kis_snapshot["last_message_at"]
                if kis_enabled and isinstance(kis_snapshot["last_message_at"], str)
                else None,
            ),
            "last_execution_at": self._latest_timestamp(
                self.upbit_last_execution_at if upbit_enabled else None,
                kis_snapshot["last_execution_at"]
                if kis_enabled and isinstance(kis_snapshot["last_execution_at"], str)
                else None,
            ),
            "last_pingpong_at": kis_snapshot["last_pingpong_at"]
            if kis_enabled
            else None,
        }


async def main(mode: str = "both") -> None:
    """메인 엔트리포인트"""
    logging.basicConfig(
        level=getattr(logging, settings.LOG_LEVEL, logging.INFO),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    configure_dependency_log_levels()
    service_name = {
        "upbit": "auto-trader-upbit-ws",
        "kis": "auto-trader-kis-ws",
        "both": "auto-trader-websocket",
    }[mode]
    init_sentry(service_name=service_name)

    has_telegram = bool(settings.telegram_token and settings.telegram_chat_id)
    has_discord = any(
        [
            settings.discord_webhook_us,
            settings.discord_webhook_kr,
            settings.discord_webhook_crypto,
            settings.discord_webhook_alerts,
        ]
    )

    if has_telegram or has_discord:
        try:
            trade_notifier = get_trade_notifier()
            trade_notifier.configure(
                bot_token=settings.telegram_token or "",
                chat_ids=settings.telegram_chat_ids
                if settings.telegram_chat_ids
                else [],
                enabled=True,
                discord_webhook_us=settings.discord_webhook_us,
                discord_webhook_kr=settings.discord_webhook_kr,
                discord_webhook_crypto=settings.discord_webhook_crypto,
                discord_webhook_alerts=settings.discord_webhook_alerts,
            )
            logger.info(
                "Trade notifier configured: telegram=%s discord=%s",
                has_telegram,
                has_discord,
            )
        except Exception as e:
            logger.warning("Failed to configure trade notifier: %s", e, exc_info=True)
    else:
        logger.info("Trade notifier disabled: no Telegram or Discord configured")

    monitor = UnifiedWebSocketMonitor(mode=mode)

    try:
        await monitor.start()
    except KeyboardInterrupt:
        logger.info("Received KeyboardInterrupt, shutting down...")
    except Exception as e:
        capture_exception(e, process="websocket_monitor")
        logger.error(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)
    finally:
        await monitor.stop()
        try:
            trade_notifier = get_trade_notifier()
            await trade_notifier.shutdown()
        except Exception as e:
            logger.warning("Failed to shutdown trade notifier: %s", e, exc_info=True)
        logger.info("Unified WebSocket Monitor exited gracefully")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Unified websocket monitor")
    parser.add_argument(
        "--mode",
        choices=sorted(VALID_MONITOR_MODES),
        default="both",
        help="Run only selected websocket backend",
    )
    args = parser.parse_args()
    asyncio.run(main(mode=args.mode))
