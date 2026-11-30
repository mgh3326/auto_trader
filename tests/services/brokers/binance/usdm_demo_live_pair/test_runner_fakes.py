"""Runner refusal paths with a fake demo client and fake ledger (no DB, no network)."""

from __future__ import annotations

import time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import (
    actions_from_events,
)
from app.services.brokers.binance.usdm_demo_live_pair.planning import client_order_id
from app.services.brokers.binance.usdm_demo_live_pair.runner import (
    PairEvidenceUnavailable,
    PairRunner,
)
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


class FakeClient:
    credential_fingerprint = "f" * 16

    def __init__(
        self,
        *,
        position: str = "0",
        open_orders: bool = False,
        book_time: int | None = None,
    ) -> None:
        self.position = Decimal(position)
        self.open_orders = open_orders
        self.book_time = _now_ms() if book_time is None else book_time
        self.submitted: list[dict[str, Any]] = []
        self.trades: list[dict[str, Any]] = []

    async def get_preparation_state(self, *, symbol: str) -> Any:
        return SimpleNamespace(
            leverage=1, margin_type="isolated", position_amt=self.position
        )

    async def has_roundtrip_open_orders(self, *, symbol: str) -> bool:
        return self.open_orders

    async def get_roundtrip_market_data(
        self, *, symbol: str, funding: bool = False
    ) -> dict[str, Any]:
        return {
            "symbol": symbol,
            "bidPrice": "59990",
            "askPrice": "60000",
            "time": self.book_time,
        }

    async def get_symbol_info(self, *, symbol: str) -> dict[str, Any]:
        return EXCHANGE_INFO_BTCUSDT

    async def get_roundtrip_trades(
        self, *, symbol: str, order_id: str
    ) -> list[dict[str, Any]]:
        return self.trades

    async def submit_order(self, **kwargs: Any) -> None:
        self.submitted.append(kwargs)

    async def get_order(self, *, symbol: str, client_order_id: str) -> Any:
        # Non-terminal evidence: the runner must not treat this as settled.
        return SimpleNamespace(
            status="NEW",
            broker_order_id="1",
            side="BUY",
            order_type="LIMIT",
            raw_response_redacted={},
        )


class FakeLedger:
    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}

    async def get_by_client_order_id(self, cid: str) -> Any:
        return self.rows.get(cid)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def runner_for(client: FakeClient) -> PairRunner:
    runner = PairRunner(client, session=None, trend_lane=no_trend_lane)  # type: ignore[arg-type]
    runner.ledger = FakeLedger()  # type: ignore[assignment]
    return runner


def entry_actions(*, side: str = "BUY") -> list[Any]:
    return actions_from_events(
        journal((claim(ENTRY_KEY, side, exit_order=False), filled_outcome()))
    )


@pytest.mark.asyncio
async def test_plan_only_plans_the_mirror_and_never_posts() -> None:
    client = FakeClient()
    results = await runner_for(client).run(entry_actions(), plan_only=True)
    assert results[0]["outcome"] == "planned"
    assert results[0]["side"] == "BUY" and results[0]["qty"] == "0.001"
    assert client.submitted == []


@pytest.mark.asyncio
async def test_foreign_demo_position_blocks_the_symbol_without_posting() -> None:
    client = FakeClient(position="0.5")
    results = await runner_for(client).run(entry_actions(), plan_only=True)
    assert results[0]["outcome"] == "unresolved"
    assert "foreign" in results[0]["reason"]
    assert client.submitted == []


@pytest.mark.asyncio
async def test_open_order_on_the_symbol_blocks_the_mirror() -> None:
    client = FakeClient(open_orders=True)
    results = await runner_for(client).run(entry_actions(), plan_only=True)
    assert (
        results[0]["outcome"] == "unresolved" and "open order" in results[0]["reason"]
    )


@pytest.mark.asyncio
async def test_stale_demo_book_is_refused_before_any_claim() -> None:
    client = FakeClient(book_time=BASE_MS - 60_000)
    runner = runner_for(client)
    [result] = await runner.run(entry_actions())
    assert result == {
        "claim_key": ENTRY_KEY,
        "outcome": "refused",
        "reason": "book_stale",
    }
    assert client.submitted == [] and runner.ledger.rows == {}  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_blocked_symbol_halts_its_later_legs() -> None:
    client = FakeClient(position="0.5")
    later_exit = actions_from_events(
        journal(
            (claim(ENTRY_KEY, "BUY", exit_order=False), filled_outcome()),
            (
                claim(EXIT_KEY, "SELL", exit_order=True, entry_key=ENTRY_KEY),
                filled_outcome(update_ms=BASE_MS + 1),
            ),
        )
    )
    results = await runner_for(client).run(later_exit, plan_only=True)
    assert [item["outcome"] for item in results] == [
        "unresolved",
        "blocked_by_prior_leg",
    ]
    assert client.submitted == []


@pytest.mark.asyncio
async def test_trade_evidence_is_complete_only_when_trades_cover_the_fill() -> None:
    client = FakeClient()
    runner = runner_for(client)
    facts = {"broker_order_id": "9001", "executed_qty": "0.001"}
    client.trades = [
        {
            "qty": "0.001",
            "orderId": 9001,
            "side": "BUY",
            "positionSide": "BOTH",
            "commission": "0.0300",
            "commissionAsset": "USDT",
            "realizedPnl": "0",
        }
    ]
    complete = await runner.trade_evidence("BTCUSDT", facts, "BUY")
    assert complete == {
        "status": "complete",
        "fee": "0.0300",
        "realized_pnl": "0",
        "fee_asset": "USDT",
    }

    client.trades = [dict(client.trades[0], qty="0.0009")]
    assert (await runner.trade_evidence("BTCUSDT", facts, "BUY"))[
        "reason"
    ] == "trades_do_not_cover_fill"

    client.trades = [dict(client.trades[0], qty="0.001", commissionAsset="BTC")]
    assert (await runner.trade_evidence("BTCUSDT", facts, "BUY"))[
        "reason"
    ] == "fee_asset_not_usdt"


@pytest.mark.asyncio
async def test_zero_fill_is_recorded_as_known_zero_not_as_missing() -> None:
    client = FakeClient()
    evidence = await runner_for(client).trade_evidence(
        "BTCUSDT", {"broker_order_id": "1", "executed_qty": "0"}, "BUY"
    )
    assert evidence["status"] == "complete" and evidence["fee"] == "0"


@pytest.mark.asyncio
async def test_pre_existing_unsettled_leg_blocks_the_next_expected_position() -> None:
    client = FakeClient()
    runner = runner_for(client)
    actions = entry_actions()
    runner.ledger.rows[  # type: ignore[attr-defined]
        "pl" + __import__("hashlib").sha256(ENTRY_KEY.encode()).hexdigest()[:30]
    ] = SimpleNamespace(
        side="BUY",
        extra_metadata={
            "source": "hk7516-demo-live-pair",
            "pair_of": ENTRY_KEY,
            "credential_fingerprint": client.credential_fingerprint,
        },
        product="usdm_futures",
        venue_host="demo-fapi.binance.com",
        lifecycle_state="planned",
        client_order_id=client_order_id(ENTRY_KEY),
        parent_client_order_id=None,
    )
    with pytest.raises(PairEvidenceUnavailable):
        await runner.expected_net("BTCUSDT", actions)
