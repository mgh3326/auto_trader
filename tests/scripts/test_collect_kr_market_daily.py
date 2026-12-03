"""CLI entry-point contract for the manual KR market daily collector."""

from __future__ import annotations

import sys

import pytest

from app.core import cli
from app.services.research_candles import session_segment
from scripts import collect_kr_market_daily

pytestmark = pytest.mark.unit


def test_main_dry_run_bootstraps_and_fetches_without_database(
    monkeypatch, capsys
) -> None:
    events: list[str] = []

    class FakeClient:
        def __init__(self) -> None:
            events.append("client")

        async def fetch_breadth(self, market: str) -> dict[str, object]:
            events.append(f"breadth:{market}")
            return {
                "market": market,
                "up_count": 1,
                "down_count": 0,
                "flat_count": 0,
                "total_count": 1,
                "fetched_count": 1,
                "complete": True,
            }

        async def fetch_investors(self, market, bizdate):
            events.append(f"investors:{market}:{bizdate.isoformat()}")
            return []

        async def fetch_deposits(self):
            events.append("deposits")
            return []

    monkeypatch.setattr(
        collect_kr_market_daily,
        "NaverMarketDailyClient",
        FakeClient,
    )
    monkeypatch.setattr(
        cli,
        "setup_logging_and_sentry",
        lambda *, service_name: events.append(f"logging:{service_name}"),
    )
    monkeypatch.setattr(
        collect_kr_market_daily,
        "_today_kst",
        lambda: collect_kr_market_daily.date(2026, 11, 26),
    )
    monkeypatch.setattr(sys, "argv", ["collect_kr_market_daily", "--dry-run"])
    monkeypatch.setattr(
        session_segment,
        "session_segment_of",
        lambda *_: session_segment.KRX_AFTER,
    )

    assert collect_kr_market_daily.main() == 0
    assert events == [
        "logging:collect_kr_market_daily",
        "client",
        "breadth:KOSPI",
        "breadth:KOSDAQ",
        "investors:KOSPI:2026-11-26",
        "investors:KOSDAQ:2026-11-26",
        "deposits",
    ]
    assert '"inserted": null' in capsys.readouterr().out


def _run_main(monkeypatch, argv: list[str], client_cls: type, today=(2026, 12, 2)):
    monkeypatch.setattr(collect_kr_market_daily, "NaverMarketDailyClient", client_cls)
    monkeypatch.setattr(cli, "setup_logging_and_sentry", lambda **_: None)
    monkeypatch.setattr(
        collect_kr_market_daily,
        "_today_kst",
        lambda: collect_kr_market_daily.date(*today),
    )
    monkeypatch.setattr(sys, "argv", ["collect_kr_market_daily", *argv])
    return collect_kr_market_daily.main()


class _IntradayClient:
    failing: set[tuple[str, str]] = set()

    async def fetch_investor_intraday(self, venue: str, market: str):
        from app.services.kr_market_daily.client import InvestorFetchError

        if (venue, market) in self.failing:
            raise InvestorFetchError("intraday payload invalid: ValueError")
        return []


def test_default_mode_is_daily_and_intraday_rejects_a_date(monkeypatch) -> None:
    assert collect_kr_market_daily.parse_args([]).mode == "daily"
    with pytest.raises(SystemExit):
        collect_kr_market_daily.parse_args(
            ["--mode", "intraday", "--date", "2026-12-01"]
        )
    assert collect_kr_market_daily.parse_args(["--mode", "confirm"]).commit is False


def test_intraday_dry_run_polls_without_a_database_and_exits_zero(
    monkeypatch, capsys
) -> None:
    code = _run_main(monkeypatch, ["--mode", "intraday"], _IntradayClient)
    out = capsys.readouterr().out
    assert code == 0
    assert '"status": "ok"' in out and "KRX_KOSPI" in out and "NXT_KOSDAQ" in out


def test_intraday_exits_one_when_any_series_failed(monkeypatch, capsys) -> None:
    class Failing(_IntradayClient):
        failing = {("NXT", "KOSPI")}

    assert _run_main(monkeypatch, ["--mode", "intraday"], Failing) == 1
    assert '"status": "partial"' in capsys.readouterr().out


class _ConfirmClient:
    async def fetch_investors(self, market, bizdate):
        return [
            {
                "investor_code": "8000",
                "investor_name": "개인",
                "net_amount": 1,
                "buy_amount": 1,
                "sell_amount": 0,
                "buy_quantity": 1,
                "sell_quantity": 0,
                "amount_unit": "KRW",
                "quantity_unit": "주",
            }
        ]


def test_confirm_mode_exit_code_follows_the_ten_kst_boundary(
    monkeypatch, capsys
) -> None:
    from datetime import UTC, datetime

    from app.services.kr_market_daily import collector

    class Clock:
        @staticmethod
        def now(tz):
            return datetime(2026, 12, 2, 0, 42, tzinfo=UTC)  # 09:42 KST

    monkeypatch.setattr(collector, "datetime", Clock)
    assert _run_main(monkeypatch, ["--mode", "confirm"], _ConfirmClient) == 1
    assert '"confirmed": false' in capsys.readouterr().out

    class Later(Clock):
        @staticmethod
        def now(tz):
            return datetime(2026, 12, 2, 1, 5, tzinfo=UTC)  # 10:05 KST

    monkeypatch.setattr(collector, "datetime", Later)
    assert _run_main(monkeypatch, ["--mode", "confirm"], _ConfirmClient) == 0
    assert '"confirmed": true' in capsys.readouterr().out


def test_confirm_mode_on_a_holiday_is_a_successful_noop(monkeypatch, capsys) -> None:
    code = _run_main(
        monkeypatch, ["--mode", "confirm"], _ConfirmClient, today=(2026, 12, 5)
    )
    assert code == 0 and "not_a_session" in capsys.readouterr().out
