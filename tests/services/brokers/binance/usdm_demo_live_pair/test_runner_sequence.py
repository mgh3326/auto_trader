"""Claim-before-POST and never-resend, with a recording fake ledger (no DB, no network)."""

from __future__ import annotations

import time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.brokers.binance.demo.ledger.repository import RESERVATION_RESERVED
from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import (
    actions_from_events,
)
from app.services.brokers.binance.usdm_demo_live_pair.planning import client_order_id
from app.services.brokers.binance.usdm_demo_live_pair.runner import PairRunner
from tests.services.brokers.binance.usdm_demo_live_pair.conftest import (
    ENTRY_KEY,
    EXCHANGE_INFO_BTCUSDT,
    claim,
    filled_outcome,
    journal,
    no_trend_lane,
)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class Recorder:
    def __init__(self) -> None:
        self.events: list[str] = []


class FakeSession:
    def __init__(self, recorder: Recorder) -> None:
        self.recorder = recorder

    async def commit(self) -> None:
        self.recorder.events.append("commit")


class FakeLedger:
    def __init__(self, recorder: Recorder) -> None:
        self.recorder = recorder
        self.rows: dict[str, SimpleNamespace] = {}

    async def get_by_client_order_id(self, cid: str) -> Any:
        return self.rows.get(cid)

    async def resolve_or_create_instrument(self, **_: Any) -> int:
        return 7

    async def reserve_root_planned(self, **kwargs: Any) -> Any:
        self.recorder.events.append("claim")
        row = SimpleNamespace(
            client_order_id=kwargs["client_order_id"],
            side=kwargs["side"],
            qty=kwargs["qty"],
            price=kwargs["price"],
            lifecycle_state="planned",
            parent_client_order_id=None,
            instrument_id=7,
            product="usdm_futures",
            venue_host="demo-fapi.binance.com",
            extra_metadata=dict(kwargs["extra_metadata"]),
        )
        self.rows[row.client_order_id] = row
        return SimpleNamespace(status=RESERVATION_RESERVED, row=row)

    async def record_planned(self, **kwargs: Any) -> Any:
        self.recorder.events.append("claim")
        row = SimpleNamespace(
            client_order_id=kwargs["client_order_id"],
            side=kwargs["side"],
            qty=kwargs["qty"],
            price=kwargs["price"],
            lifecycle_state="planned",
            parent_client_order_id=kwargs.get("parent_client_order_id"),
            instrument_id=kwargs["instrument_id"],
            product=kwargs["product"],
            venue_host=kwargs["venue_host"],
            extra_metadata=dict(kwargs["extra_metadata"]),
        )
        self.rows[row.client_order_id] = row
        return row

    def _move(self, cid: str, state: str, merge: dict[str, Any] | None) -> None:
        row = self.rows[cid]
        row.lifecycle_state = state
        if merge:
            row.extra_metadata.update(merge)

    async def record_previewed(
        self, *, client_order_id: str, now: Any, extra_metadata_merge: Any = None
    ) -> None:
        self._move(client_order_id, "previewed", extra_metadata_merge)

    async def record_validated(
        self, *, client_order_id: str, now: Any, extra_metadata_merge: Any = None
    ) -> None:
        self._move(client_order_id, "validated", extra_metadata_merge)

    async def record_submitted(
        self, *, client_order_id: str, broker_order_id: str, now: Any
    ) -> None:
        self._move(client_order_id, "submitted", None)

    async def record_filled(
        self, *, client_order_id: str, now: Any, extra_metadata_merge: Any = None
    ) -> None:
        self._move(client_order_id, "filled", extra_metadata_merge)

    async def record_cancelled(
        self, *, client_order_id: str, now: Any, extra_metadata_merge: Any = None
    ) -> None:
        self._move(client_order_id, "cancelled", extra_metadata_merge)

    async def record_closed(
        self, *, client_order_id: str, now: Any, extra_metadata_merge: Any = None
    ) -> None:
        self._move(client_order_id, "closed", extra_metadata_merge)

    async def record_reconciled(
        self, *, client_order_id: str, now: Any, extra_metadata_merge: Any = None
    ) -> None:
        self._move(client_order_id, "reconciled", extra_metadata_merge)


class SequencedClient:
    credential_fingerprint = "f" * 16

    def __init__(self, recorder: Recorder, *, fill: str = "0.001") -> None:
        self.recorder = recorder
        self.fill = fill
        self.submitted: list[dict[str, Any]] = []

    async def get_preparation_state(self, *, symbol: str) -> Any:
        return SimpleNamespace(
            leverage=1,
            margin_type="isolated",
            position_amt=Decimal(0) if not self.submitted else Decimal(self.fill),
        )

    async def has_roundtrip_open_orders(self, *, symbol: str) -> bool:
        return False

    async def get_roundtrip_market_data(
        self, *, symbol: str, funding: bool = False
    ) -> dict[str, Any]:
        return {
            "symbol": symbol,
            "bidPrice": "59990",
            "askPrice": "60000",
            "time": _now_ms(),
        }

    async def get_symbol_info(self, *, symbol: str) -> dict[str, Any]:
        return EXCHANGE_INFO_BTCUSDT

    async def submit_order(self, **kwargs: Any) -> None:
        self.recorder.events.append("submit")
        self.submitted.append(kwargs)

    async def get_order(self, *, symbol: str, client_order_id: str) -> Any:
        body = {
            "clientOrderId": client_order_id,
            "symbol": symbol,
            "executedQty": self.fill,
            "avgPrice": "60010" if self.fill != "0" else "0",
            "origQty": "0.001",
            "price": "60120.0",
            "timeInForce": "IOC",
            "reduceOnly": False,
            "positionSide": "BOTH",
            "time": 1_764_464_400_000,
            "updateTime": 1_764_464_400_500,
        }
        return SimpleNamespace(
            status="FILLED" if self.fill == "0.001" else "EXPIRED",
            broker_order_id="9001",
            side="BUY",
            order_type="LIMIT",
            raw_response_redacted=body,
        )


def make_runner(recorder: Recorder, client: SequencedClient) -> PairRunner:
    runner = PairRunner(client, session=FakeSession(recorder), trend_lane=no_trend_lane)  # type: ignore[arg-type]
    runner.ledger = FakeLedger(recorder)  # type: ignore[assignment]
    return runner


def entry() -> list[Any]:
    return actions_from_events(
        journal((claim(ENTRY_KEY, "BUY", exit_order=False), filled_outcome()))
    )


@pytest.mark.asyncio
async def test_claim_commits_before_the_single_post() -> None:
    recorder = Recorder()
    client = SequencedClient(recorder)
    result = await make_runner(recorder, client).run(entry())
    assert result[0]["outcome"] == "entry_open"
    assert len(client.submitted) == 1
    assert recorder.events.index("claim") < recorder.events.index("submit")
    assert client.submitted[0]["client_order_id"] == client_order_id(ENTRY_KEY)
    assert client.submitted[0]["time_in_force"] == "IOC"
    assert client.submitted[0]["reduce_only"] is False


@pytest.mark.asyncio
async def test_rerun_never_posts_an_existing_claim_again() -> None:
    recorder = Recorder()
    client = SequencedClient(recorder)
    runner = make_runner(recorder, client)
    await runner.run(entry())
    await runner.run(entry())
    assert len(client.submitted) == 1
    assert recorder.events.count("claim") == 1


@pytest.mark.asyncio
async def test_expired_ioc_settles_as_a_known_zero_and_closes_the_claim() -> None:
    recorder = Recorder()
    client = SequencedClient(recorder, fill="0")
    runner = make_runner(recorder, client)
    [result] = await runner.run(entry())
    row = runner.ledger.rows[client_order_id(ENTRY_KEY)]  # type: ignore[attr-defined]
    assert row.lifecycle_state == "reconciled"
    assert row.extra_metadata["ioc"]["executed_qty"] == "0"
    assert result["outcome"] == "entry_unfilled"
    assert len(client.submitted) == 1


class FundingClient(SequencedClient):
    def __init__(self, recorder: Recorder) -> None:
        super().__init__(recorder)
        self.funding_windows: list[tuple[int, int]] = []

    async def get_roundtrip_trades(
        self, *, symbol: str, order_id: str
    ) -> list[dict[str, Any]]:
        return [
            {
                "qty": "0.001",
                "orderId": int(order_id),
                "side": "BUY",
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


@pytest.mark.asyncio
async def test_funding_window_runs_to_the_last_exit_not_the_entry() -> None:
    """Findings 3 and 4: an exit names its entry by the P4 key, not the hashed demo id."""
    from tests.services.brokers.binance.usdm_demo_live_pair.conftest import EXIT_KEY

    recorder = Recorder()
    client = FundingClient(recorder)
    runner = make_runner(recorder, client)
    root_facts = {
        "broker_order_id": "9001",
        "executed_qty": "0.001",
        "avg_price": "60010",
        "order_time": 1_764_464_400_000,
        "update_time": 1_764_464_400_500,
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
    exit_cid = client_order_id(EXIT_KEY)
    runner.ledger.rows[root.client_order_id] = root  # type: ignore[attr-defined]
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
            "ioc": {"executed_qty": "0.001", "update_time": 1_764_464_900_000},
        },
    )
    exit_action = actions_from_events(
        journal(
            (claim(ENTRY_KEY, "BUY", exit_order=False), filled_outcome()),
            (
                claim(EXIT_KEY, "SELL", exit_order=True, entry_key=ENTRY_KEY),
                filled_outcome(),
            ),
        )
    )[1]
    await runner._reconcile_flat_root(root, "BTCUSDT", [exit_action], root_facts)  # type: ignore[arg-type]
    assert client.funding_windows == [(1_764_464_400_000, 1_764_464_900_000)]


def test_local_reserved_status_matches_the_ledger_repository() -> None:
    """The runner mirrors the ledger's reserved status without importing the repository."""
    from app.services.brokers.binance.demo.ledger import repository
    from app.services.brokers.binance.usdm_demo_live_pair import runner

    assert runner.RESERVATION_RESERVED == repository.RESERVATION_RESERVED
