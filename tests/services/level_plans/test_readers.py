"""hk 7464 — reader routing and cutoff proof (no database)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.level_plans import readers

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NOW = datetime(2026, 11, 27, 0, 30, tzinfo=UTC)


class _Result:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return self._rows

    def mappings(self) -> list:
        return self._rows


class _Row:
    def __init__(self, **fields: object) -> None:
        self.__dict__.update(fields)


class _Session:
    """Records each statement's SQL text and replays the next queued rows."""

    def __init__(self, *results: list) -> None:
        self.queued = list(results)
        self.statements: list[str] = []

    async def execute(self, statement: object, params: dict | None = None) -> _Result:
        self.statements.append(str(statement))
        return _Result(self.queued.pop(0) if self.queued else [])


def _bar_row(symbol: str, when: datetime, close: str = "100") -> _Row:
    return _Row(
        symbol=symbol,
        time=when,
        open=Decimal(close),
        high=Decimal(close),
        low=Decimal(close),
        close=Decimal(close),
        volume=Decimal("1"),
    )


async def test_us_and_us_day_read_the_us_candle_table() -> None:
    for market in ("us", "us_day"):
        # 11-26 (Thanksgiving) is not a session; use the 11-25 session.
        session = _Session([_bar_row("AAPL", NOW - timedelta(days=2))])
        bars = await readers.bars_for(session, market, ["AAPL"], cutoff=NOW)
        assert "public.us_candles_1d" in session.statements[0]
        assert len(bars["AAPL"]) == 1


async def test_kr_nxt_reads_the_krx_candle_table() -> None:
    session = _Session([_bar_row("005930", NOW - timedelta(days=1))])
    bars = await readers.bars_for(session, "kr_nxt", ["005930"], cutoff=NOW)
    assert "public.kr_candles_1d" in session.statements[0]
    assert "venue = 'KRX'" in session.statements[0]
    assert len(bars["005930"]) == 1


async def test_a_kr_bar_is_kept_at_a_0840_kst_cutoff_the_next_day() -> None:
    # 08:40 KST on 11-27 == 23:40 UTC on 11-26. Yesterday's KRX bar closes at
    # 20:00 KST (11:00 UTC) and is therefore already provably closed.
    cutoff = datetime(2026, 11, 26, 23, 40, tzinfo=UTC)
    session = _Session([_bar_row("005930", datetime(2026, 11, 26, tzinfo=UTC))])
    bars = await readers.bars_for(session, "kr", ["005930"], cutoff=cutoff)
    assert len(bars["005930"]) == 1


async def test_same_day_generic_daily_bar_cannot_substitute_for_the_auction() -> None:
    cutoff = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)  # 19:00 KST
    session = _Session([_bar_row("005930", datetime(2026, 11, 26, tzinfo=UTC))])
    bars = await readers.bars_for(session, "kr", ["005930"], cutoff=cutoff)
    assert bars.get("005930", ()) == ()


async def test_a_us_bar_closes_at_the_xnys_close_not_a_utc_midnight() -> None:
    bar_day = datetime(2026, 11, 25, tzinfo=UTC)  # XNYS session
    # 10:00 ET on 11-26 is after the 16:00 ET close on 11-25.
    kept = await readers.bars_for(
        _Session([_bar_row("AAPL", bar_day)]),
        "us",
        ["AAPL"],
        cutoff=datetime(2026, 11, 26, 15, 0, tzinfo=UTC),
    )
    assert len(kept["AAPL"]) == 1
    dropped = await readers.bars_for(
        _Session([_bar_row("AAPL", bar_day)]),
        "us",
        ["AAPL"],
        cutoff=datetime(2026, 11, 25, 20, 0, tzinfo=UTC),  # 15:00 ET
    )
    assert dropped.get("AAPL", ()) == ()


async def test_daily_plan_bounds_fold_every_effective_row() -> None:
    rows = [
        # The newest version carries only the candidate row (action "new").
        _Row(
            symbol="005930",
            row_kind="candidate",
            account_ref=None,
            action="new",
            seq=2,
            body={
                "max_buy_price": "70000",
                "valid_until": "2026-11-27T15:00:00+09:00",
            },
        ),
        # An older version's holding row is still effective and says trim.
        _Row(
            symbol="005930",
            row_kind="holding",
            account_ref="acct_" + "0" * 32,
            action="trim",
            seq=1,
            body={"min_sell_price": "80000"},
        ),
    ]
    bounds = await readers.daily_plan_bounds(
        _Session(rows), date(2026, 11, 27), ["005930"]
    )
    bound = bounds["005930"]
    assert bound.actionable is False
    assert bound.actions == ("new", "trim")
    assert bound.max_buy_price == Decimal("70000")
    assert bound.min_sell_price == Decimal("80000")
    assert bound.version_seq == 2


async def test_upbit_reads_instruments_then_crypto_bars() -> None:
    session = _Session(
        [_Row(id=7, venue_symbol="KRW-BTC")],
        [
            _Row(
                symbol="KRW-BTC",
                time=NOW - timedelta(days=1),
                open=Decimal("1000"),
                high=Decimal("1010"),
                low=Decimal("990"),
                close=Decimal("1000"),
                volume=Decimal("1"),
            )
        ],
    )
    bars = await readers.bars_for(session, "upbit", ["KRW-BTC"], cutoff=NOW)
    assert "public.crypto_instruments" in session.statements[0]
    assert "public.crypto_candles_1d" in session.statements[1]
    assert len(bars["KRW-BTC"]) == 1


async def test_consensus_upside_is_used_only_up_to_the_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def stub_view(fetched_at: str):
        async def read(
            session: object,
            symbol: str,
            *,
            through: date,
            cutoff: datetime,
            require_target: bool,
        ) -> dict:
            assert require_target is True
            assert cutoff == NOW
            assert through == readers.local_date("kr", NOW)
            return {
                "status": "parsed",
                "fetched_at": fetched_at,
                "revision": {"목표주가": {"current": {"value": "120"}}},
            }

        return read

    monkeypatch.setattr(
        "app.services.fnguide_consensus.query.read_latest_consensus",
        await stub_view("2026-11-26T23:00:00+00:00"),
    )
    got = await readers.non_price_inputs(
        _Session([], []),
        "kr",
        ["005930"],
        cutoff=NOW,
        session_date=NOW.date(),
        closes={"005930": Decimal("100")},
    )
    assert got["005930"].consensus_upside_pct == Decimal("20.00")

    monkeypatch.setattr(
        "app.services.fnguide_consensus.query.read_latest_consensus",
        await stub_view("2026-11-27T01:00:00+00:00"),
    )
    late = await readers.non_price_inputs(
        _Session([], []),
        "kr",
        ["005930"],
        cutoff=NOW,
        session_date=NOW.date(),
        closes={"005930": Decimal("100")},
    )
    assert late["005930"].consensus_upside_pct is None


async def test_upbit_symbols_without_an_instrument_get_no_bars() -> None:
    session = _Session([])
    bars = await readers.bars_for(session, "upbit", ["KRW-XXX"], cutoff=NOW)
    assert bars == {"KRW-XXX": ()}
