"""SELECT-only reader shapes with a fake session (hk 7356); DB round trip is CI's."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.services.upbit_exec_candidates import events as ev
from app.services.upbit_exec_candidates import reader

pytestmark = pytest.mark.unit

NOW = datetime(2030, 3, 4, 9, 8, 30, tzinfo=UTC)


class _Result:
    def __init__(self, rows=None, scalar=None) -> None:
        self._rows = rows or []
        self._scalar = scalar

    def mappings(self):
        return list(self._rows)

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._scalar


class _Session:
    def __init__(self, results) -> None:
        self.results = list(results)
        self.statements: list[str] = []

    async def execute(self, statement, params=None):
        self.statements.append(str(statement))
        return self.results.pop(0)


def _row(symbol, kind, days_ago, notice_id):
    released = NOW - timedelta(days=days_ago)
    return {
        "symbol": symbol,
        "release_time_utc": released,
        "source_event_id": notice_id,
        "first_received_at": released,
        "notice_kind": kind,
    }


@pytest.mark.asyncio
async def test_an_old_suspension_outside_the_window_is_still_read() -> None:
    session = _Session(
        [
            _Result(rows=[_row("AAA", "deposit_withdrawal_resume", 2, "2")]),
            _Result(
                rows=[
                    _row("AAA", "deposit_withdrawal_resume", 2, "2"),
                    _row("DASH", "deposit_withdrawal_suspend", 45, "1"),
                ]
            ),
        ]
    )
    notices = await reader.load_notices(session, now=NOW)
    assert sorted(n.source_event_id for n in notices) == ["1", "2"]
    view = ev.judge(
        market="KRW-DASH",
        market_event=None,
        notices=ev.group_notices(notices)["DASH"],
        feed=ev.NoticeFeed(state=ev.NOTICE_FEED_OK, newest_received_at=NOW),
    )
    assert view.deposit_withdrawal == ev.DEPOSIT_SUSPENDED
    assert "DISTINCT ON (symbol)" in session.statements[1]


@pytest.mark.asyncio
async def test_previous_snapshot_with_no_rows_is_empty_not_none() -> None:
    session = _Session([_Result(scalar=7), _Result(rows=[])])
    assert await reader.load_previous_event_reasons(session, now=NOW) == {}
    none = _Session([_Result(scalar=None)])
    assert await reader.load_previous_event_reasons(none, now=NOW) is None


@pytest.mark.asyncio
async def test_previous_rows_keep_only_event_reasons() -> None:
    session = _Session(
        [_Result(scalar=7), _Result(rows=[("KRW-A", ["spread_wide", "warning"])])]
    )
    assert await reader.load_previous_event_reasons(session, now=NOW) == {
        "KRW-A": ["warning"]
    }


def test_markets_without_a_recent_bar_are_kept_by_the_price_query() -> None:
    sql = str(reader._PRICE_SQL)
    assert "LEFT JOIN LATERAL" in sql.split("FROM public.crypto_instruments i", 1)[1]
    assert " JOIN LATERAL" not in sql.replace("LEFT JOIN LATERAL", "")
