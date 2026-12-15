from __future__ import annotations

import datetime as dt
import decimal

import pytest
import pytest_asyncio
import sqlalchemy as sa

from app.core.timezone import today_kst
from app.models.invest_screener_snapshot import InvestScreenerSnapshot
from app.models.investor_flow_snapshot import InvestorFlowSnapshot
from app.models.kr_symbol_universe import KRSymbolUniverse
from app.services.invest_view_model.double_buy_screener import (
    load_double_buy_from_snapshots,
)

# Test symbols use a 9-prefix range to stay isolated from real KR symbols and
# from sibling tests that already claim "900xxx" ranges.
_TEST_SYMBOLS = [
    "911000",
    "910001",
    "919999",
    "912000",
    "913000",
    "913001",
    "913002",
    "913003",
    "914000",
    "915001",
    "915002",
]


@pytest_asyncio.fixture(autouse=True)
async def _clean_double_buy_test_rows(snapshot_partition_session, monkeypatch):
    """Wipe just the rows this test owns before and after each test.

    The persistent test DB is shared with other suites, so we never TRUNCATE —
    we only delete rows scoped to the synthetic symbols below.
    """
    from app.services.invest_screener_snapshots import partition_health
    from app.services.invest_screener_snapshots.partition_health import (
        HealthyPartition,
    )

    async def _resolve_raw_latest_partition(
        session,
        *,
        model,
        date_col,
        market_col,
        market,
        **_kwargs,
    ):
        # The rollback-only fixture gives this test an isolated table history,
        # so keep the production market-wide partition selection intact.
        newest = (
            await session.execute(
                sa.select(sa.func.max(date_col)).where(market_col == market)
            )
        ).scalar_one_or_none()
        if newest is None:
            return None
        row_count = int(
            (
                await session.execute(
                    sa.select(sa.func.count())
                    .select_from(model)
                    .where(market_col == market, date_col == newest)
                )
            ).scalar()
            or 0
        )
        return HealthyPartition(
            partition_date=newest,
            row_count=row_count,
            coverage_ratio=1.0,
            is_fallback=False,
            healthy=True,
        )

    monkeypatch.setattr(
        partition_health,
        "resolve_healthy_partition",
        _resolve_raw_latest_partition,
    )

    async def _purge() -> None:
        await snapshot_partition_session.execute(
            sa.delete(InvestorFlowSnapshot).where(
                InvestorFlowSnapshot.market == "kr",
                InvestorFlowSnapshot.symbol.in_(_TEST_SYMBOLS),
            )
        )
        await snapshot_partition_session.execute(
            sa.delete(InvestScreenerSnapshot).where(
                InvestScreenerSnapshot.market == "kr",
                InvestScreenerSnapshot.symbol.in_(_TEST_SYMBOLS),
            )
        )
        await snapshot_partition_session.execute(
            sa.delete(KRSymbolUniverse).where(
                KRSymbolUniverse.symbol.in_(_TEST_SYMBOLS)
            )
        )
        await snapshot_partition_session.commit()

    await _purge()
    yield
    await _purge()


@pytest.mark.asyncio
async def test_returns_rows_filtered_by_double_buy_and_positive_change_rate(
    snapshot_partition_session,
):
    today = today_kst()
    snapshot_partition_session.add_all(
        [
            KRSymbolUniverse(
                symbol="911000",
                name="진원생명과학",
                exchange="KOSPI",
                is_active=True,
            ),
            KRSymbolUniverse(
                symbol="910001",
                name="제외종목ETF",
                exchange="KOSPI",
                is_active=True,
            ),
        ]
    )
    prior = today - dt.timedelta(
        days=1
    )  # ROB-431: prior flow partition for the DoD delta
    snapshot_partition_session.add_all(
        [
            # today: both flows higher than the prior session → qualifies (DoD ↑).
            InvestorFlowSnapshot(
                market="kr",
                symbol="911000",
                snapshot_date=today,
                foreign_net=1_000_000,
                institution_net=2_000_000,
                double_buy=True,
                double_sell=False,
                source="naver_finance",
            ),
            # prior session: lower net-buy so today's > prior.
            InvestorFlowSnapshot(
                market="kr",
                symbol="911000",
                snapshot_date=prior,
                foreign_net=500_000,
                institution_net=1_000_000,
                double_buy=True,
                double_sell=False,
                source="naver_finance",
            ),
            InvestorFlowSnapshot(
                market="kr",
                symbol="910001",
                snapshot_date=today,
                foreign_net=-1,
                institution_net=-1,
                double_buy=False,
                double_sell=True,
                source="naver_finance",
            ),
        ]
    )
    snapshot_partition_session.add_all(
        [
            InvestScreenerSnapshot(
                market="kr",
                symbol="911000",
                snapshot_date=today,
                latest_close=decimal.Decimal("12000"),
                change_amount=decimal.Decimal("2000"),
                prev_close=decimal.Decimal("10000"),
                change_rate=decimal.Decimal("20.0"),
                daily_volume=100_000,
                closes_window=[10000, 12000],
                source="kis",
            ),
            InvestScreenerSnapshot(
                market="kr",
                symbol="910001",
                snapshot_date=today,
                latest_close=decimal.Decimal("900"),
                prev_close=decimal.Decimal("1000"),
                change_rate=decimal.Decimal("-10.0"),
                daily_volume=50_000,
                closes_window=[1000, 900],
                source="kis",
            ),
        ]
    )
    await snapshot_partition_session.commit()

    result = await load_double_buy_from_snapshots(
        snapshot_partition_session, market="kr", limit=20
    )

    assert result is not None
    rows = result.rows
    # Cross-test contamination guard: if other test data exists in the same
    # snapshot date partition, we still expect 911000 to be present and
    # 910001 (negative change_rate) to be filtered out.
    symbols = [r["symbol"] for r in rows]
    assert "911000" in symbols
    assert "910001" not in symbols
    target = next(r for r in rows if r["symbol"] == "911000")
    assert target["change_rate"] == pytest.approx(20.0)
    assert target["double_buy"] is True
    assert target["_screener_snapshot_state"] in {"fresh", "stale"}
    # ROB-512: 포맷터(priceLabel)는 row["close"]를 읽는다 — latest_close만 있으면
    # 쌍끌이 결과의 현재가가 '-'로 렌더된다.
    assert target["close"] == pytest.approx(12000.0)
    assert target["change_amount"] == pytest.approx(2000.0)
    assert target["latest_close"] == pytest.approx(12000.0)  # 기존 소비자 호환 유지


@pytest.mark.asyncio
async def test_returns_none_when_no_snapshots():
    """When the latest-date lookup yields NULL, helper must signal `missing`.

    Uses a mocked AsyncSession because the shared test DB has rows owned by
    other suites that we must not delete to satisfy this case.
    """
    from unittest.mock import AsyncMock, MagicMock

    null_scalar = MagicMock()
    null_scalar.scalar_one_or_none.return_value = None

    session = MagicMock()
    session.execute = AsyncMock(return_value=null_scalar)

    result = await load_double_buy_from_snapshots(session, market="kr", limit=20)
    assert result is None


@pytest.mark.asyncio
async def test_excludes_non_common_stock_by_name_heuristic(snapshot_partition_session):
    today = today_kst()
    snapshot_partition_session.add(
        KRSymbolUniverse(
            symbol="919999",
            name="KODEX 200 ETF",
            exchange="KOSPI",
            is_active=True,
        )
    )
    snapshot_partition_session.add(
        InvestorFlowSnapshot(
            market="kr",
            symbol="919999",
            snapshot_date=today,
            foreign_net=10,
            institution_net=10,
            double_buy=True,
            double_sell=False,
            source="naver_finance",
        )
    )
    snapshot_partition_session.add(
        InvestScreenerSnapshot(
            market="kr",
            symbol="919999",
            snapshot_date=today,
            latest_close=decimal.Decimal("10000"),
            prev_close=decimal.Decimal("9000"),
            change_rate=decimal.Decimal("11.0"),
            daily_volume=1,
            closes_window=[9000, 10000],
            source="kis",
        )
    )
    await snapshot_partition_session.commit()

    result = await load_double_buy_from_snapshots(
        snapshot_partition_session, market="kr", limit=20
    )
    assert result is not None
    rows = result.rows
    # ETF must not appear; other symbols already in the DB are allowed but
    # 919999 must be excluded by the name heuristic.
    assert all(r["symbol"] != "919999" for r in rows)


@pytest.mark.asyncio
async def test_returns_none_when_market_is_not_kr(snapshot_partition_session):
    # No DB hit expected — short-circuits at the market guard
    result = await load_double_buy_from_snapshots(
        snapshot_partition_session, market="us", limit=20
    )
    assert result is None


@pytest.mark.asyncio
async def test_state_is_stale_when_price_snapshot_date_differs_from_flow_snapshot_date(
    snapshot_partition_session,
):
    # Construct a scenario where flow_snapshot_date < price_snapshot_date so the
    # latest-partition lookups return different dates → row should be tagged "stale".
    flow_date = today_kst() - dt.timedelta(days=1)
    price_date = flow_date + dt.timedelta(days=1)
    symbol = "912000"

    snapshot_partition_session.add(
        KRSymbolUniverse(
            symbol=symbol, name="테스트종목", is_active=True, exchange="KOSPI"
        )
    )
    snapshot_partition_session.add_all(
        [
            InvestorFlowSnapshot(
                market="kr",
                symbol=symbol,
                snapshot_date=flow_date,
                foreign_net=1,
                institution_net=1,
                double_buy=True,
                double_sell=False,
                source="naver_finance",
            ),
            # ROB-431: prior flow partition with lower net so the DoD delta passes.
            InvestorFlowSnapshot(
                market="kr",
                symbol=symbol,
                snapshot_date=flow_date - dt.timedelta(days=1),
                foreign_net=0,
                institution_net=0,
                double_buy=False,
                double_sell=False,
                source="naver_finance",
            ),
        ]
    )
    snapshot_partition_session.add(
        InvestScreenerSnapshot(
            market="kr",
            symbol=symbol,
            snapshot_date=price_date,
            latest_close=decimal.Decimal("10000"),
            prev_close=decimal.Decimal("9000"),
            change_rate=decimal.Decimal("11.0"),
            daily_volume=1,
            closes_window=[9000, 9500, 9800, 9900, 10000],
            source="kis",
        )
    )
    await snapshot_partition_session.commit()

    result = await load_double_buy_from_snapshots(
        snapshot_partition_session, market="kr", limit=20
    )

    assert result is not None
    rows = result.rows
    # find our test symbol (shared DB may have other rows)
    target = next((r for r in rows if r["symbol"] == symbol), None)
    assert target is not None, (
        f"expected {symbol} in results, got {[r['symbol'] for r in rows]}"
    )
    assert target["_screener_snapshot_state"] == "stale"


@pytest.mark.asyncio
async def test_double_buy_returns_snapshot_load_result_with_reason(monkeypatch):
    """Drive flow_hp healthy/non-fallback + price_hp healthy/non-fallback, but
    candidate query yields 0 qualifiers -> healthy_no_matches."""
    from app.models.invest_screener_snapshot import InvestScreenerSnapshot
    from app.models.investor_flow_snapshot import InvestorFlowSnapshot
    from app.services.invest_screener_snapshots.partition_health import HealthyPartition
    from app.services.invest_view_model.double_buy_screener import (
        load_double_buy_from_snapshots,
    )
    from tests.test_invest_view_model_screener_service import (
        _FakeExecuteResult,
        _FakeSession,
    )

    flow_hp = HealthyPartition(
        partition_date=dt.date(2026, 6, 3),
        row_count=3800,
        coverage_ratio=1.0,
        is_fallback=False,
        healthy=True,
    )
    price_hp = HealthyPartition(
        partition_date=dt.date(2026, 6, 3),
        row_count=3800,
        coverage_ratio=1.0,
        is_fallback=False,
        healthy=True,
    )

    async def _fake_resolve(session, model, **kwargs):
        if model == InvestorFlowSnapshot:
            return flow_hp
        elif model == InvestScreenerSnapshot:
            return price_hp
        return None

    import app.services.invest_screener_snapshots.partition_health as ph

    monkeypatch.setattr(ph, "resolve_healthy_partition", _fake_resolve)

    # session execute returns 2000 count for universe_count, and then empty list for candidate_stmt
    session = _FakeSession(
        [
            _FakeExecuteResult(scalar_rows=[2000]),  # active_universe_count
            _FakeExecuteResult(rows=[]),  # candidate query (empty)
        ]
    )

    result = await load_double_buy_from_snapshots(session, market="kr", limit=10)
    assert result is not None
    assert result.rows == []
    assert result.partition_date == dt.date(2026, 6, 3)
    assert result.degradation_reason == "healthy_no_matches"
    assert result.coverage_label is None


@pytest.mark.asyncio
async def test_dod_delta_includes_only_both_sides_increasing(
    snapshot_partition_session,
):
    """ROB-431: only symbols whose foreign AND institution net-buy BOTH rose vs the
    prior session qualify; flat/decrease/one-side-only are excluded (fail-closed)."""
    today = today_kst()
    prior = today - dt.timedelta(days=1)
    cases = {
        "913000": ((100, 100), (200, 200)),  # both ↑ → include
        "913001": ((100, 100), (100, 200)),  # foreign flat → exclude
        "913002": ((100, 100), (200, 50)),  # institution ↓ → exclude
        "913003": ((100, 100), (200, 100)),  # institution flat → exclude
    }
    for sym, ((pf, pi), (tf, ti)) in cases.items():
        snapshot_partition_session.add(
            KRSymbolUniverse(
                symbol=sym, name=f"종목{sym}", exchange="KOSPI", is_active=True
            )
        )
        snapshot_partition_session.add_all(
            [
                InvestorFlowSnapshot(
                    market="kr",
                    symbol=sym,
                    snapshot_date=prior,
                    foreign_net=pf,
                    institution_net=pi,
                    double_buy=False,
                    double_sell=False,
                    source="naver_finance",
                ),
                InvestorFlowSnapshot(
                    market="kr",
                    symbol=sym,
                    snapshot_date=today,
                    foreign_net=tf,
                    institution_net=ti,
                    double_buy=False,
                    double_sell=False,
                    source="naver_finance",
                ),
            ]
        )
        snapshot_partition_session.add(
            InvestScreenerSnapshot(
                market="kr",
                symbol=sym,
                snapshot_date=today,
                latest_close=decimal.Decimal("11000"),
                prev_close=decimal.Decimal("10000"),
                change_rate=decimal.Decimal("10.0"),
                daily_volume=1,
                closes_window=[10000, 11000],
                source="kis",
            )
        )
    await snapshot_partition_session.commit()

    result = await load_double_buy_from_snapshots(
        snapshot_partition_session, market="kr", limit=50
    )
    assert result is not None
    got = {r["symbol"] for r in result.rows}
    assert "913000" in got  # both increased
    assert {"913001", "913002", "913003"}.isdisjoint(got)  # flat/decrease/one-side


@pytest.mark.asyncio
async def test_dod_delta_excluded_when_no_prior_flow_partition(
    snapshot_partition_session,
):
    """ROB-431: with no prior flow partition the DoD delta can't be computed →
    fail-closed (no qualifiers), never a level-only fallback."""
    today = today_kst()
    sym = "914000"
    snapshot_partition_session.add(
        KRSymbolUniverse(
            symbol=sym, name="단일파티션주", exchange="KOSPI", is_active=True
        )
    )
    snapshot_partition_session.add(
        InvestorFlowSnapshot(
            market="kr",
            symbol=sym,
            snapshot_date=today,
            foreign_net=1_000_000,
            institution_net=1_000_000,
            double_buy=True,
            double_sell=False,
            source="naver_finance",
        )
    )
    snapshot_partition_session.add(
        InvestScreenerSnapshot(
            market="kr",
            symbol=sym,
            snapshot_date=today,
            latest_close=decimal.Decimal("11000"),
            prev_close=decimal.Decimal("10000"),
            change_rate=decimal.Decimal("10.0"),
            daily_volume=1,
            closes_window=[10000, 11000],
            source="kis",
        )
    )
    await snapshot_partition_session.commit()

    result = await load_double_buy_from_snapshots(
        snapshot_partition_session, market="kr", limit=20
    )
    assert result is not None
    # No prior flow partition for this symbol's date → level-only would have
    # included it (net>0); DoD must NOT.
    assert all(r["symbol"] != sym for r in result.rows)


@pytest.mark.asyncio
async def test_null_flow_and_holding_columns_never_crash_or_qualify(
    snapshot_partition_session,
):
    """#900: the trend JSON leaves foreign_holding_* NULL-able and may produce
    NULL net flows. The screener must (a) not crash on NULL holding columns and
    (b) fail closed — a NULL net can never satisfy the DoD-increase predicate."""
    today = today_kst()
    prior = today - dt.timedelta(days=1)

    # 915001: qualifying DoD increase + NULL holding columns → still qualifies.
    snapshot_partition_session.add(
        KRSymbolUniverse(
            symbol="915001", name="널보유주", exchange="KOSPI", is_active=True
        )
    )
    snapshot_partition_session.add_all(
        [
            InvestorFlowSnapshot(
                market="kr",
                symbol="915001",
                snapshot_date=prior,
                foreign_net=100,
                institution_net=100,
                foreign_holding_shares=None,
                foreign_holding_rate=None,
                double_buy=False,
                double_sell=False,
                source="naver_finance",
            ),
            InvestorFlowSnapshot(
                market="kr",
                symbol="915001",
                snapshot_date=today,
                foreign_net=200,
                institution_net=300,
                foreign_holding_shares=None,
                foreign_holding_rate=None,
                double_buy=True,
                double_sell=False,
                source="naver_finance",
            ),
        ]
    )
    # 915002: NULL nets on the latest partition → must NOT qualify (NULL >
    # anything is NULL → excluded, fail-closed).
    snapshot_partition_session.add(
        KRSymbolUniverse(
            symbol="915002", name="널순매수", exchange="KOSPI", is_active=True
        )
    )
    snapshot_partition_session.add_all(
        [
            InvestorFlowSnapshot(
                market="kr",
                symbol="915002",
                snapshot_date=prior,
                foreign_net=100,
                institution_net=100,
                double_buy=False,
                double_sell=False,
                source="naver_finance",
            ),
            InvestorFlowSnapshot(
                market="kr",
                symbol="915002",
                snapshot_date=today,
                foreign_net=None,
                institution_net=None,
                double_buy=False,
                double_sell=False,
                source="naver_finance",
            ),
        ]
    )
    snapshot_partition_session.add_all(
        [
            InvestScreenerSnapshot(
                market="kr",
                symbol="915001",
                snapshot_date=today,
                latest_close=decimal.Decimal("11000"),
                prev_close=decimal.Decimal("10000"),
                change_rate=decimal.Decimal("10.0"),
                daily_volume=1,
                closes_window=[10000, 11000],
                source="kis",
            ),
            InvestScreenerSnapshot(
                market="kr",
                symbol="915002",
                snapshot_date=today,
                latest_close=decimal.Decimal("11000"),
                prev_close=decimal.Decimal("10000"),
                change_rate=decimal.Decimal("10.0"),
                daily_volume=1,
                closes_window=[10000, 11000],
                source="kis",
            ),
        ]
    )
    await snapshot_partition_session.commit()

    result = await load_double_buy_from_snapshots(
        snapshot_partition_session, market="kr", limit=50
    )
    assert result is not None
    got = {r["symbol"] for r in result.rows}
    assert "915001" in got  # NULL holding columns do not block qualification
    assert "915002" not in got  # NULL flows fail closed
