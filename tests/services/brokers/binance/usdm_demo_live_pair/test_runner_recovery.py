"""Regression tests for the demo mirror runner (hk 7516, mergewake r866689448x).

Each test documents the defect it guards against. Fakes replace the demo client
and ledger, so no database or network is touched.
"""

from __future__ import annotations

import dataclasses
import time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.brokers.binance.demo.errors import BinanceDemoOrderNotFound
from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import (
    actions_from_events,
)
from app.services.brokers.binance.usdm_demo_live_pair.planning import client_order_id
from app.services.brokers.binance.usdm_demo_live_pair.runner import PairRunner
from tests.services.brokers.binance.usdm_demo_live_pair.conftest import (
    BASE_MS,
    ENTRY_KEY,
    EXCHANGE_INFO_BTCUSDT,
    EXIT_KEY,
    claim,
    filled_outcome,
    journal,
    no_trend_lane,
)
from tests.services.brokers.binance.usdm_demo_live_pair.test_runner_sequence import (
    FakeLedger,
    FakeSession,
    Recorder,
)

OTHER_KEY = "p4-" + "3" * 30


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class EchoClient:
    """Fills every submitted IOC at its own limit unless its cid is pending."""

    credential_fingerprint = "f" * 16

    def __init__(
        self, recorder: Recorder, *, ask: str = "60000", bid: str = "59990"
    ) -> None:
        self.recorder = recorder
        self.ask = ask
        self.bid = bid
        self.submitted: list[dict[str, Any]] = []
        self.pending: set[str] = set()
        self.funding_windows: list[tuple[int, int]] = []
        self._next_id = 9000

    def _filled(self, order: dict[str, Any]) -> bool:
        return order["client_order_id"] not in self.pending

    async def get_preparation_state(self, *, symbol: str) -> Any:
        held = Decimal(0)
        for order in self.submitted:
            if order["symbol"] == symbol and self._filled(order):
                held += order["qty"] if order["side"] == "BUY" else -order["qty"]
        return SimpleNamespace(leverage=1, margin_type="isolated", position_amt=held)

    async def has_roundtrip_open_orders(self, *, symbol: str) -> bool:
        return False

    async def get_roundtrip_market_data(
        self, *, symbol: str, funding: bool = False
    ) -> dict[str, Any]:
        return {
            "symbol": symbol,
            "bidPrice": self.bid,
            "askPrice": self.ask,
            "time": _now_ms(),
        }

    async def get_symbol_info(self, *, symbol: str) -> dict[str, Any]:
        return EXCHANGE_INFO_BTCUSDT

    async def submit_order(self, **kwargs: Any) -> None:
        self.recorder.events.append("submit")
        self._next_id += 1
        self.submitted.append({**kwargs, "broker_order_id": str(self._next_id)})

    def _order(self, client_order_id: str) -> dict[str, Any]:
        return next(
            o for o in self.submitted if o["client_order_id"] == client_order_id
        )

    async def get_order(self, *, symbol: str, client_order_id: str) -> Any:
        order = self._order(client_order_id)
        filled = self._filled(order)
        qty = str(order["qty"]) if filled else "0"
        body = {
            "clientOrderId": client_order_id,
            "symbol": symbol,
            "executedQty": qty,
            "avgPrice": str(order["price"]) if filled else "0",
            "origQty": str(order["qty"]),
            "price": str(order["price"]),
            "timeInForce": "IOC",
            "reduceOnly": order["reduce_only"],
            "positionSide": "BOTH",
            "time": BASE_MS,
            "updateTime": BASE_MS + 1_000,
        }
        return SimpleNamespace(
            status="FILLED" if filled else "NEW",
            broker_order_id=order["broker_order_id"],
            side=order["side"],
            order_type="LIMIT",
            raw_response_redacted=body,
        )

    async def get_roundtrip_trades(
        self, *, symbol: str, order_id: str
    ) -> list[dict[str, Any]]:
        order = next(
            (o for o in self.submitted if o["broker_order_id"] == order_id), None
        )
        if order is None or not self._filled(order):
            return []
        return [
            {
                "qty": str(order["qty"]),
                "orderId": int(order_id),
                "side": order["side"],
                "positionSide": "BOTH",
                "commission": "0.03",
                "commissionAsset": "USDT",
                "realizedPnl": "0",
            }
        ]

    async def get_roundtrip_income(
        self, *, symbol: str, start_ms: int, end_ms: int, income_type: str
    ) -> list[dict[str, Any]]:
        self.funding_windows.append((start_ms, end_ms))
        return []


def _runner(client: EchoClient) -> tuple[PairRunner, Recorder]:
    recorder = client.recorder
    runner = PairRunner(client, session=FakeSession(recorder), trend_lane=no_trend_lane)  # type: ignore[arg-type]
    runner.ledger = FakeLedger(recorder)  # type: ignore[assignment]
    return runner, recorder


def _entry_action() -> Any:
    [action] = actions_from_events(
        journal((claim(ENTRY_KEY, "BUY", exit_order=False), filled_outcome()))
    )
    return action


@pytest.mark.asyncio
async def test_decision_quote_is_the_demo_planned_reference() -> None:
    """Finding: decision_quote stored the P4 quote, not the demo book reference.

    The demo book ask is 60100 while the live decision quote is 60000. The stored
    decision_quote must be the demo reference the IOC was planned against.
    """

    client = EchoClient(Recorder(), ask="60100")
    runner, _ = _runner(client)
    await runner.run([_entry_action()])
    row = runner.ledger.rows[client_order_id(ENTRY_KEY)]  # type: ignore[attr-defined]
    assert row.extra_metadata["decision_quote"] == "60100"


@pytest.mark.asyncio
async def test_order_not_found_blocks_only_its_symbol() -> None:
    """Finding: BinanceDemoOrderNotFound escaped run and stopped unrelated symbols.

    The BTC claim is not found on Binance, so it is unresolved. The ETH action
    must still be processed in the same batch.
    """

    class NotFoundOnBtc(EchoClient):
        async def get_order(self, *, symbol: str, client_order_id: str) -> Any:
            if symbol == "BTCUSDT":
                raise BinanceDemoOrderNotFound("not found")
            return await super().get_order(
                symbol=symbol, client_order_id=client_order_id
            )

    client = NotFoundOnBtc(Recorder())
    runner, _ = _runner(client)
    btc = _entry_action()
    eth = dataclasses.replace(btc, symbol="ETHUSDT", claim_key=OTHER_KEY)
    results = await runner.run([btc, eth])
    assert results[0]["outcome"] == "unresolved"
    assert results[0]["reason"] == "order not found; claim stays query-only"
    assert results[1]["outcome"] == "entry_open"
    assert len(client.submitted) == 2


@pytest.mark.asyncio
async def test_unsettled_exit_is_recovered_by_query_without_resending() -> None:
    """Finding: an unsettled exit blocked every later run forever.

    Run 1 leaves the exit pending. Run 2, once Binance reports it filled, must
    settle it from evidence and reconcile the root, with no second POST.
    """
    client = EchoClient(Recorder())
    runner, _ = _runner(client)
    entry_key_action = _entry_action()
    [exit_action] = actions_from_events(
        journal(
            (
                claim(EXIT_KEY, "SELL", exit_order=True, entry_key=ENTRY_KEY),
                filled_outcome(),
            ),
        )
    )
    actions = [entry_key_action, exit_action]
    client.pending = {client_order_id(EXIT_KEY)}
    first = await runner.run(actions)
    assert first[1]["outcome"] == "unresolved"

    client.pending = set()
    second = await runner.run(actions)
    exit_row = runner.ledger.rows[client_order_id(EXIT_KEY)]  # type: ignore[attr-defined]
    assert exit_row.extra_metadata["ioc"]["executed_qty"] == "0.001"
    assert second[0]["outcome"] == "reconciled"
    assert len(client.submitted) == 2  # one POST per leg, none resent


@pytest.mark.asyncio
async def test_refused_exit_without_a_claim_does_not_block_the_root() -> None:
    """Finding (high): an exit that was never claimed made the root unreconcilable forever.

    The exit has no ledger row (refused before claim). Reconciling the flat root
    must skip it, not raise PairEvidenceUnavailable on every retry.
    """
    client = EchoClient(Recorder())
    runner, _ = _runner(client)
    root_facts = {
        "broker_order_id": "9001",
        "executed_qty": "0.001",
        "avg_price": "60010",
        "order_time": BASE_MS,
        "update_time": BASE_MS + 1_000,
    }
    root = SimpleNamespace(
        client_order_id=client_order_id(ENTRY_KEY),
        side="BUY",
        parent_client_order_id=None,
        lifecycle_state="filled",
        instrument_id=7,
        product="usdm_futures",
        venue_host="demo-fapi.binance.com",
        extra_metadata={
            "source": "hk7516-demo-live-pair",
            "pair_of": ENTRY_KEY,
            "ioc": root_facts,
        },
    )
    runner.ledger.rows[root.client_order_id] = root  # type: ignore[attr-defined]
    [refused_exit] = actions_from_events(
        journal(
            (
                claim(EXIT_KEY, "SELL", exit_order=True, entry_key=ENTRY_KEY),
                filled_outcome(),
            )
        )
    )
    result = await runner._reconcile_flat_root(
        root, "BTCUSDT", [refused_exit], root_facts
    )  # type: ignore[arg-type]
    assert result["outcome"] == "reconciled"


@pytest.mark.asyncio
async def test_not_sent_exit_child_does_not_crash_the_reconcile() -> None:
    """Findings (medium): a NOT_SENT exit stores no update_time and used to raise KeyError.

    The batch-wide crash loop came from that KeyError escaping run(). A zero-fill
    NOT_SENT child must be skipped for funding and the root reconciles.
    """
    client = EchoClient(Recorder())
    runner, _ = _runner(client)
    root_facts = {
        "broker_order_id": "9001",
        "executed_qty": "0.001",
        "avg_price": "60010",
        "order_time": BASE_MS,
        "update_time": BASE_MS + 1_000,
    }
    root = SimpleNamespace(
        client_order_id=client_order_id(ENTRY_KEY),
        side="BUY",
        parent_client_order_id=None,
        lifecycle_state="filled",
        instrument_id=7,
        product="usdm_futures",
        venue_host="demo-fapi.binance.com",
        extra_metadata={
            "source": "hk7516-demo-live-pair",
            "pair_of": ENTRY_KEY,
            "ioc": root_facts,
        },
    )
    runner.ledger.rows[root.client_order_id] = root  # type: ignore[attr-defined]
    exit_cid = client_order_id(EXIT_KEY)
    runner.ledger.rows[exit_cid] = SimpleNamespace(  # type: ignore[attr-defined]
        client_order_id=exit_cid,
        side="SELL",
        parent_client_order_id=root.client_order_id,
        lifecycle_state="reconciled",
        instrument_id=7,
        product="usdm_futures",
        venue_host="demo-fapi.binance.com",
        extra_metadata={
            "source": "hk7516-demo-live-pair",
            "pair_of": EXIT_KEY,
            "credential_fingerprint": client.credential_fingerprint,
            "ioc": {
                "broker_order_id": None,
                "status": "NOT_SENT",
                "executed_qty": "0",
                "avg_price": "0",
                "reason": "book_stale_before_post",
            },
        },
    )
    [exit_action] = actions_from_events(
        journal(
            (
                claim(EXIT_KEY, "SELL", exit_order=True, entry_key=ENTRY_KEY),
                filled_outcome(),
            )
        )
    )
    result = await runner._reconcile_flat_root(
        root, "BTCUSDT", [exit_action], root_facts
    )  # type: ignore[arg-type]
    assert result["outcome"] == "reconciled"
