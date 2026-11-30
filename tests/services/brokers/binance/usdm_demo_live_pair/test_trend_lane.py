"""hk 7643: the demo pair skips symbols the TREND lane owns (no DB, no network)."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.brokers.binance.usdm_demo_live_pair.daily import build_daily_report
from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import (
    actions_from_events,
)
from app.services.brokers.binance.usdm_demo_live_pair.planning import client_order_id
from app.services.brokers.binance.usdm_demo_live_pair.runner import PairRunner
from app.services.brokers.binance.usdm_demo_live_pair.trend_lane import (
    BLOCK_TREND_UNREADABLE,
    SKIP_TREND_ENTRY,
    SKIP_TREND_SYMBOL,
    HeldWindow,
    TrendLane,
    TrendLaneUnreadable,
    trend_skip_reason,
)
from tests.services.brokers.binance.usdm_demo_live_pair.conftest import (
    ENTRY_KEY,
    EXIT_KEY,
    claim,
    filled_outcome,
    journal,
)
from tests.services.brokers.binance.usdm_demo_live_pair.test_gate_and_cli import (
    load_cli,
)
from tests.services.brokers.binance.usdm_demo_live_pair.test_runner_sequence import (
    FakeLedger,
    FakeSession,
    Recorder,
    SequencedClient,
)

UTC = dt.UTC


class TrapClient(SequencedClient):
    """Records every demo read; a TREND-owned symbol must see none of them."""

    def __init__(self, recorder: Recorder, *, position: str | None = None) -> None:
        super().__init__(recorder)
        self.reads: list[str] = []
        self.position = None if position is None else Decimal(position)

    async def get_preparation_state(self, *, symbol: str) -> Any:
        self.reads.append("preparation_state")
        if self.position is not None:
            return SimpleNamespace(
                leverage=1, margin_type="isolated", position_amt=self.position
            )
        return await super().get_preparation_state(symbol=symbol)

    async def get_roundtrip_market_data(self, **kwargs: Any) -> dict[str, Any]:
        self.reads.append("book")
        return await super().get_roundtrip_market_data(**kwargs)


def lane_of(*symbols: str, windows: tuple[HeldWindow, ...] = ()) -> Any:
    async def read() -> TrendLane:
        return TrendLane(active_symbols=frozenset(symbols), held_windows=windows)

    return read


async def failing_lane() -> TrendLane:
    raise ConnectionError("db down")


def runner(client: SequencedClient, recorder: Recorder, lane: Any) -> PairRunner:
    r = PairRunner(client, session=FakeSession(recorder), trend_lane=lane)  # type: ignore[arg-type]
    r.ledger = FakeLedger(recorder)  # type: ignore[assignment]
    return r


def entry_actions() -> list[Any]:
    return actions_from_events(
        journal((claim(ENTRY_KEY, "BUY", exit_order=False), filled_outcome()))
    )


def round_trip() -> list[Any]:
    return actions_from_events(
        journal(
            (claim(ENTRY_KEY, "BUY", exit_order=False), filled_outcome()),
            (
                claim(EXIT_KEY, "SELL", exit_order=True, entry_key=ENTRY_KEY),
                filled_outcome(order_id=7002),
            ),
        )
    )


# --- runner -------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("plan_only", [True, False])
async def test_trend_held_symbol_is_skipped_without_any_demo_order(
    plan_only: bool,
) -> None:
    recorder = Recorder()
    # TREND's own short sits on the shared account; the pair must not touch it.
    client = TrapClient(recorder, position="-0.5")
    results = await runner(client, recorder, lane_of("BTCUSDT")).run(
        entry_actions(), plan_only=plan_only
    )
    assert results == [
        {
            "claim_key": ENTRY_KEY,
            "symbol": "BTCUSDT",
            "outcome": "skipped",
            "reason": SKIP_TREND_SYMBOL,
        }
    ]
    assert client.submitted == [] and client.reads == []
    assert "claim" not in recorder.events and "commit" not in recorder.events


@pytest.mark.asyncio
async def test_non_trend_symbol_on_a_flat_account_is_mirrored_as_before() -> None:
    recorder = Recorder()
    client = TrapClient(recorder)
    results = await runner(client, recorder, lane_of("ETHUSDT")).run(entry_actions())
    assert results[0]["outcome"] == "entry_open"
    assert len(client.submitted) == 1
    assert client.submitted[0]["client_order_id"] == client_order_id(ENTRY_KEY)
    assert recorder.events.index("claim") < recorder.events.index("submit")


@pytest.mark.asyncio
@pytest.mark.parametrize("plan_only", [True, False])
async def test_unreadable_trend_lane_blocks_every_pair(plan_only: bool) -> None:
    recorder = Recorder()
    client = TrapClient(recorder)
    actions = round_trip()
    results = await runner(client, recorder, failing_lane).run(
        actions, plan_only=plan_only
    )
    assert [r["outcome"] for r in results] == ["blocked", "blocked"]
    assert {r["reason"] for r in results} == {BLOCK_TREND_UNREADABLE}
    assert results[0]["error_class"] == "ConnectionError"
    assert client.submitted == [] and client.reads == []
    assert recorder.events == []


@pytest.mark.asyncio
async def test_a_reader_returning_the_wrong_shape_also_blocks() -> None:
    async def bogus() -> Any:
        return {"active_symbols": []}

    recorder = Recorder()
    client = TrapClient(recorder)
    results = await runner(client, recorder, bogus).run(entry_actions())
    assert results[0]["outcome"] == "blocked"
    assert client.submitted == []


@pytest.mark.asyncio
async def test_unexplained_position_on_a_non_trend_symbol_still_blocks() -> None:
    recorder = Recorder()
    client = TrapClient(recorder, position="0.5")
    results = await runner(client, recorder, lane_of("ETHUSDT")).run(entry_actions())
    assert results[0]["outcome"] == "unresolved"
    assert results[0]["reason"] == "foreign or unexplained demo position"
    assert client.submitted == []


@pytest.mark.asyncio
async def test_an_existing_claim_is_only_settled_even_on_a_trend_symbol() -> None:
    recorder = Recorder()
    client = TrapClient(recorder)
    pair = runner(client, recorder, lane_of())
    await pair.run(entry_actions())
    assert len(client.submitted) == 1
    pair.trend_lane = lane_of("BTCUSDT")
    results = await pair.run(entry_actions())
    # Query-only settlement of the pair's own claim, never a second POST.
    assert results[0]["outcome"] == "entry_open"
    assert len(client.submitted) == 1


@pytest.mark.asyncio
async def test_exit_of_a_skipped_entry_is_skipped_not_refused() -> None:
    claimed = dt.datetime(2026, 11, 30, 0, 30, tzinfo=UTC)
    exited = dt.datetime(2026, 11, 30, 3, 0, tzinfo=UTC)
    windows = (HeldWindow(symbol="BTCUSDT", start=claimed, end=exited),)
    recorder = Recorder()
    client = TrapClient(recorder)
    results = await runner(client, recorder, lane_of(windows=windows)).run(round_trip())
    assert [(r["outcome"], r["reason"]) for r in results] == [
        ("skipped", SKIP_TREND_SYMBOL),
        ("skipped", SKIP_TREND_ENTRY),
    ]
    assert client.submitted == [] and client.reads == []


# --- pure predicate -----------------------------------------------------------


def test_a_held_window_covers_only_claims_inside_it() -> None:
    [entry] = entry_actions()  # claimed 2026-11-30T01:00Z
    before = HeldWindow("BTCUSDT", dt.datetime(2026, 11, 29, tzinfo=UTC), None)
    ended = HeldWindow(
        "BTCUSDT",
        dt.datetime(2026, 11, 29, tzinfo=UTC),
        dt.datetime(2026, 11, 30, 1, 0, tzinfo=UTC),
    )
    other = HeldWindow("ETHUSDT", dt.datetime(2026, 11, 29, tzinfo=UTC), None)
    lane = TrendLane(frozenset())
    assert trend_skip_reason(entry, lane, [entry]) is None
    covered = TrendLane(frozenset(), (before,))
    assert trend_skip_reason(entry, covered, [entry]) == SKIP_TREND_SYMBOL
    # end is exclusive; another symbol's window never covers.
    assert trend_skip_reason(entry, TrendLane(frozenset(), (ended,)), [entry]) is None
    assert trend_skip_reason(entry, TrendLane(frozenset(), (other,)), [entry]) is None


def test_naive_window_times_are_refused() -> None:
    with pytest.raises(TrendLaneUnreadable):
        TrendLane(
            frozenset(), (HeldWindow("BTCUSDT", dt.datetime(2026, 11, 30), None),)
        )


# --- report -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_report_lists_skipped_pairs_apart_from_not_mirrored() -> None:
    eth = claim("p4-" + "3" * 30, "BUY", exit_order=False)
    eth["symbol"] = "ETHUSDT"
    actions = actions_from_events(
        journal(
            (claim(ENTRY_KEY, "BUY", exit_order=False), filled_outcome()),
            (eth, filled_outcome(order_id=7003)),
        )
    )
    recorder = Recorder()
    pair = runner(TrapClient(recorder), recorder, lane_of("BTCUSDT"))
    lane, _ = await pair.read_trend_lane()
    report = await build_daily_report(
        pair,
        actions,
        day=dt.date(2026, 11, 30),
        live_reader=None,
        trend_lane=lane,
    )
    by_symbol = {row["symbol"]: row for row in report["pairs"]}
    assert by_symbol["BTCUSDT"]["demo"]["status"] == "skipped"
    assert by_symbol["BTCUSDT"]["skip_reason"] == SKIP_TREND_SYMBOL
    assert by_symbol["ETHUSDT"]["demo"]["status"] == "not_mirrored"
    assert by_symbol["ETHUSDT"]["skip_reason"] is None
    assert report["pair_counts"] == {"claimed": 0, "skipped": 1, "not_mirrored": 1}
    assert report["trend_lane"] == "read"

    unread = await build_daily_report(
        pair,
        actions,
        day=dt.date(2026, 11, 30),
        live_reader=None,
        trend_lane=None,
    )
    assert unread["trend_lane"] == "unreadable"
    assert {row["demo"]["status"] for row in unread["pairs"]} == {"not_mirrored"}


# --- CLI TREND reader and exit code ---------------------------------------------


def _signal(key: str, symbol: str, **extra: Any) -> SimpleNamespace:
    return SimpleNamespace(
        signal_key=key,
        symbol=symbol,
        entered_at=extra.get("entered_at"),
        exit_at=extra.get("exit_at"),
    )


class FakeTrendService:
    """Exposes only the read methods the CLI may call; any write would AttributeError."""

    def __init__(
        self,
        *,
        active: tuple[Any, ...] = (),
        intents: tuple[Any, ...] = (),
        held: tuple[Any, ...] = (),
        by_key: dict[str, Any] | None = None,
    ) -> None:
        self.active, self.intents, self.held = active, intents, held
        self.by_key = by_key or {}

    async def list_active_signals(self) -> tuple[Any, ...]:
        return self.active

    async def list_unresolved_intents(self) -> tuple[Any, ...]:
        return self.intents

    async def list_held_signal_windows(self) -> tuple[Any, ...]:
        return self.held

    async def get_signal(self, signal_key: str) -> Any:
        return self.by_key.get(signal_key)


@pytest.mark.asyncio
async def test_cli_reader_owns_active_signals_and_non_terminal_intents() -> None:
    entered = dt.datetime(2026, 11, 29, tzinfo=UTC)
    service = FakeTrendService(
        active=(_signal("s-btc", "BTCUSDT"),),
        # An exit intent still working on a signal no longer in the active set.
        intents=(SimpleNamespace(signal_key="s-sol"),),
        held=(_signal("s-eth", "ETHUSDT", entered_at=entered, exit_at=None),),
        by_key={"s-sol": _signal("s-sol", "SOLUSDT")},
    )
    lane = await load_cli().trend_lane_reader(service)()
    assert lane.active_symbols == {"BTCUSDT", "SOLUSDT"}
    assert lane.held_windows == (HeldWindow("ETHUSDT", entered, None),)


@pytest.mark.asyncio
async def test_cli_reader_fails_closed_on_an_intent_without_its_signal() -> None:
    service = FakeTrendService(intents=(SimpleNamespace(signal_key="s-gone"),))
    with pytest.raises(TrendLaneUnreadable):
        await load_cli().trend_lane_reader(service)()


def test_cli_exits_nonzero_when_pairs_are_blocked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = load_cli()

    async def fake_run(mode: str, **_: Any) -> dict[str, Any]:
        return {
            "mode": mode,
            "results": [{"outcome": "blocked", "reason": BLOCK_TREND_UNREADABLE}],
        }

    monkeypatch.setattr(cli, "_run", fake_run)
    assert cli.main(["preview"]) == 1
    assert json.loads(capsys.readouterr().out)["results"][0]["outcome"] == "blocked"

    async def skipped_run(mode: str, **_: Any) -> dict[str, Any]:
        return {"mode": mode, "results": [{"outcome": "skipped"}]}

    monkeypatch.setattr(cli, "_run", skipped_run)
    assert cli.main(["preview"]) == 0
