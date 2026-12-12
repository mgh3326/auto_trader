"""KR parts: session/PIT rules and the read paths over faked storage (hk 8849)."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.timezone import KST
from app.services.market_context import engine, kr
from app.services.market_context.engine import CalendarUnavailable, Observation

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

# 2026-12-11 is a Friday (open session); 2026-12-12/13 are the weekend.
FRI_AFTER_CLOSE = dt.datetime(2026, 12, 11, 16, 0, tzinfo=KST)
FRI_BEFORE_CLOSE = dt.datetime(2026, 12, 11, 11, 0, tzinfo=KST)
SAT = dt.datetime(2026, 12, 12, 11, 0, tzinfo=KST)


def _obs(key_date, market="KOSPI"):
    return Observation(
        event_time=kr.session_close(key_date),
        known_at=kr.session_close(key_date),
        key_date=key_date,
        data={"market": market},
    )


async def test_expected_session_is_today_only_after_the_regular_close():
    assert kr.expected_session(FRI_AFTER_CLOSE) == dt.date(2026, 12, 11)
    assert kr.expected_session(FRI_BEFORE_CLOSE) == dt.date(2026, 12, 10)
    assert kr.expected_session(SAT) == dt.date(2026, 12, 11)  # weekend: last session


async def test_unclassifiable_calendar_fails_closed(monkeypatch):
    monkeypatch.setattr(kr, "trading_session_status", lambda *_: "unknown")
    with pytest.raises(CalendarUnavailable):
        kr.expected_session(FRI_AFTER_CLOSE)


async def test_freshness_needs_the_expected_session_date():
    fresh = kr._fresh_by_date([_obs(dt.date(2026, 12, 11))], FRI_AFTER_CLOSE)
    stale = kr._fresh_by_date([_obs(dt.date(2026, 12, 10))], FRI_AFTER_CLOSE)
    assert fresh is True and stale is False
    # the day before's value is current while today's session has not closed
    assert kr._fresh_by_date([_obs(dt.date(2026, 12, 10))], FRI_BEFORE_CLOSE) is True


async def test_market_flow_needs_both_markets():
    day = dt.date(2026, 12, 11)
    assert kr._both_markets_fresh([_obs(day, "KOSPI")], FRI_AFTER_CLOSE) is False
    both = [_obs(day, "KOSPI"), _obs(day, "KOSDAQ")]
    assert kr._both_markets_fresh(both, FRI_AFTER_CLOSE) is True


async def test_nxt_daily_value_exists_only_after_20_00():
    day = dt.date(2026, 12, 11)
    assert kr.session_close(day, venue="NXT") == dt.datetime(
        2026, 12, 11, 20, tzinfo=KST
    )
    assert kr.session_close(day, venue="NXT") > kr.session_close(day)


def _flow_row(day, created, updated):
    return SimpleNamespace(
        snapshot_date=day,
        created_at=created,
        updated_at=updated,
        foreign_net=100,
        institution_net=-50,
        individual_net=-50,
        source="naver_finance",
    )


class _Db:
    def __init__(self, rows):
        self._rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def execute(self, _stmt):
        rows = self._rows
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: rows),
        )


async def test_symbol_flow_row_is_known_at_its_last_write_not_its_first_insert(
    monkeypatch,
):
    day = dt.date(2026, 12, 10)
    created = dt.datetime(2026, 12, 10, 18, 10, tzinfo=KST)
    rewritten = dt.datetime(2026, 12, 11, 10, 0, tzinfo=KST)
    monkeypatch.setattr(
        kr, "AsyncSessionLocal", lambda: _Db([_flow_row(day, created, rewritten)])
    )
    (obs,) = await kr._read_symbol_flow("005930", FRI_AFTER_CLOSE)
    assert (
        obs.known_at == rewritten
    )  # a rewrite after as_of must not look known earlier
    assert obs.data["first_received_at"] == created.isoformat()
    assert obs.data["last_written_at"] == rewritten.isoformat()
    assert obs.data["unit"] == "shares" and obs.event_time == kr.session_close(day)


async def test_symbol_flow_row_of_a_session_that_has_not_closed_is_not_returned(
    monkeypatch,
):
    today = dt.date(2026, 12, 11)
    row = _flow_row(today, FRI_AFTER_CLOSE, FRI_AFTER_CLOSE)
    monkeypatch.setattr(kr, "AsyncSessionLocal", lambda: _Db([row]))
    assert await kr._read_symbol_flow("005930", FRI_BEFORE_CLOSE) == []


async def test_symbol_flow_fetch_inserts_only_missing_dates_without_cross_sectional_fields(
    monkeypatch,
):
    from app.services.investor_flow_snapshots.repository import (
        InvestorFlowSnapshotUpsert,
    )

    def payload(day, **extra):
        return InvestorFlowSnapshotUpsert(
            market="kr",
            symbol="005930",
            snapshot_date=day,
            foreign_net=1,
            source="naver_finance",
            foreign_net_buy_rank=1,
            foreign_consecutive_buy_days=7,
            **extra,
        )

    stored_day, new_day = dt.date(2026, 12, 9), dt.date(2026, 12, 10)
    built = SimpleNamespace(
        payloads=[payload(stored_day), payload(new_day)], warnings=()
    )
    sent = []

    async def fake_build(*, symbols, days, fetcher, concurrency):
        fetcher(
            "005930", days
        ).close()  # the collector's one fetch, counted at the boundary
        return built

    class Begin:
        async def __aenter__(self):
            return SimpleNamespace(
                execute=AsyncMock(
                    return_value=SimpleNamespace(
                        scalars=lambda: SimpleNamespace(all=lambda: [stored_day])
                    )
                )
            )

        async def __aexit__(self, *_):
            return None

    written = []

    class Repo:
        def __init__(self, _db):
            pass

        async def upsert(self, item):
            written.append(item)

    monkeypatch.setattr(kr, "build_investor_flow_snapshots", fake_build)
    monkeypatch.setattr(kr, "InvestorFlowSnapshotsRepository", Repo)
    monkeypatch.setattr(kr.AsyncSessionLocal, "begin", lambda: Begin(), raising=False)
    await kr._fetch_symbol_flow("005930", FRI_AFTER_CLOSE, lambda: sent.append(1))
    assert [w.snapshot_date for w in written] == [new_day]
    assert written[0].foreign_net_buy_rank is None
    assert written[0].foreign_consecutive_buy_days is None
    assert written[0].foreign_net == 1  # the value itself is kept
    assert sent == [1]


async def test_symbol_flow_with_no_rows_built_is_a_provider_error(monkeypatch):
    async def fake_build(**_kw):
        return SimpleNamespace(payloads=[], warnings=("x",))

    monkeypatch.setattr(kr, "build_investor_flow_snapshots", fake_build)
    with pytest.raises(engine.ProviderFetchError):
        await kr._fetch_symbol_flow("005930", FRI_AFTER_CLOSE, lambda: None)


class _SeqDb(_Db):
    """Answers successive ``execute`` calls with successive row lists."""

    def __init__(self, *row_sets):
        self._sets = list(row_sets)

    async def execute(self, _stmt):
        rows = self._sets.pop(0)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))


def _investor(market, day, received, net, code="1000"):
    return SimpleNamespace(
        market=market,
        trade_date=day,
        investor_code=code,
        investor_name="개인",
        net_amount=net,
        buy_amount=None,
        sell_amount=None,
        buy_quantity=None,
        sell_quantity=None,
        amount_unit="KRW_MILLION",
        quantity_unit="shares",
        first_received_at=received,
    )


async def test_market_flow_splits_the_value_known_at_as_of_from_a_later_revision(
    monkeypatch,
):
    from decimal import Decimal

    day = dt.date(2026, 12, 10)
    first = dt.datetime(2026, 12, 10, 18, 30, tzinfo=KST)
    revised = dt.datetime(2026, 12, 11, 10, 5, tzinfo=KST)
    base = [_investor("KOSPI", day, first, Decimal("100"))]
    revision = _investor("KOSPI", day, revised, Decimal("140"))
    revision.revision_seq, revision.basis = 1, "confirmed"
    monkeypatch.setattr(kr, "AsyncSessionLocal", lambda: _SeqDb(base, [revision]))
    as_of = dt.datetime(2026, 12, 11, 9, 0, tzinfo=KST)  # before the revision arrived
    rows = await kr._read_market_flow(as_of)
    known = [o for o in rows if o.known_at <= as_of]
    late = [o for o in rows if o.known_at > as_of]
    assert [g["net_amount"] for g in known[0].data["groups"]] == ["100"]
    assert [g["net_amount"] for g in late[0].data["groups"]] == ["140"]
    assert known[0].known_at == first and late[0].known_at == revised


async def test_market_flow_has_no_late_value_when_nothing_arrived_after_as_of(
    monkeypatch,
):
    from decimal import Decimal

    day = dt.date(2026, 12, 10)
    first = dt.datetime(2026, 12, 10, 18, 30, tzinfo=KST)
    monkeypatch.setattr(
        kr,
        "AsyncSessionLocal",
        lambda: _SeqDb([_investor("KOSDAQ", day, first, Decimal("7"))], []),
    )
    rows = await kr._read_market_flow(FRI_AFTER_CLOSE)
    assert len(rows) == 1 and rows[0].known_at == first


def _program(bizdate, venue, seq, received, total):
    from decimal import Decimal

    values = {column: Decimal(total) for column in kr.PROGRAM_COLUMNS}
    return SimpleNamespace(
        market="KOSPI",
        venue=venue,
        bizdate=bizdate,
        revision_seq=seq,
        basis="daily",
        amount_unit="KRW",
        source="naver",
        first_received_at=received,
        **values,
    )


async def test_program_trading_picks_the_revision_known_at_as_of(monkeypatch):
    day = dt.date(2026, 12, 10)
    r0 = dt.datetime(2026, 12, 10, 19, 0, tzinfo=KST)
    r1 = dt.datetime(2026, 12, 11, 9, 40, tzinfo=KST)
    rows = [_program(day, "KRX", 1, r1, "20"), _program(day, "KRX", 0, r0, "10")]
    monkeypatch.setattr(kr, "AsyncSessionLocal", lambda: _Db(rows))
    as_of = dt.datetime(2026, 12, 11, 9, 0, tzinfo=KST)
    out = await kr._read_program(as_of)
    known = [o for o in out if o.known_at <= as_of]
    late = [o for o in out if o.known_at > as_of]
    assert (
        known[0].data["revision_seq"] == 0 and known[0].data["total_net_amount"] == "10"
    )
    assert late[0].data["revision_seq"] == 1


async def test_program_trading_nxt_row_is_not_known_before_nxt_closes(monkeypatch):
    day = dt.date(2026, 12, 11)
    row = _program(day, "NXT", 0, dt.datetime(2026, 12, 11, 20, 5, tzinfo=KST), "5")
    monkeypatch.setattr(kr, "AsyncSessionLocal", lambda: _Db([row]))
    assert await kr._read_program(dt.datetime(2026, 12, 11, 17, 0, tzinfo=KST)) == []


async def test_program_fetch_error_target_is_a_provider_error(monkeypatch):
    results = [SimpleNamespace(status="error", error_class="ProgramFetchError")]
    monkeypatch.setattr(kr, "collect_bizdate", AsyncMock(return_value=results))
    with pytest.raises(engine.ProviderFetchError) as caught:
        await kr._fetch_program(FRI_AFTER_CLOSE, lambda: None)
    assert caught.value.error_class == "ProgramFetchError"


async def test_short_credit_failure_keeps_the_collectors_error_class(monkeypatch):
    monkeypatch.setattr(
        kr, "_refresh_short_credit", AsyncMock(return_value="TossApiDisabled")
    )
    with pytest.raises(engine.ProviderFetchError) as caught:
        await kr._fetch_short_credit("005930", FRI_AFTER_CLOSE, lambda: None)
    assert caught.value.error_class == "TossApiDisabled"


async def test_short_credit_as_of_reader_keeps_event_and_receipt_times(monkeypatch):
    from decimal import Decimal

    from app.services.kr_short_credit import reader

    day = dt.date(2026, 12, 10)
    provider = dt.datetime(2026, 12, 10, 18, 0, tzinfo=KST)
    received = dt.datetime(2026, 12, 11, 8, 0, tzinfo=KST)
    short = SimpleNamespace(
        trade_date=day,
        provider_updated_at=provider,
        first_received_at=received,
        short_selling_volume=Decimal("1200"),
        short_selling_amount=Decimal("5.50"),
        short_selling_volume_rate=None,
        short_selling_amount_rate=Decimal("0.03215"),
        null_reasons={"short_selling_volume_rate": "provider_null"},
    )
    session = _SeqDb([short], [], [], [])
    out = await reader.read_short_credit_as_of(session, "005930", FRI_AFTER_CLOSE)
    assert [row.series for row in out] == ["short_selling"]
    row = out[0]
    assert row.values["short_selling_amount"] == "5.5"
    assert row.values["short_selling_volume_rate"] is None  # unknown, never zero
    assert row.null_reasons == {"short_selling_volume_rate": "provider_null"}
    assert row.provider_updated_at == provider and row.first_received_at == received
