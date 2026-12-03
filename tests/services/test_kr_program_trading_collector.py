"""Client pacing/host rules and collector paging for KR program trading (hk 8035)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from app.services.kr_program_trading.client import (
    NaverProgramClient,
    ProgramFetchError,
)
from app.services.kr_program_trading.collector import (
    collect_bizdate,
    exit_code,
    fetch_target,
    writable_observations,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kr_program_trading"


def _recorded_page() -> dict[str, Any]:
    payload = json.loads(
        (FIXTURES / "trend_program_date_krx_kospi_20261201.json").read_text()
    )
    payload.pop("_source", None)
    return payload


class _Response:
    def __init__(self, payload: Any, content_type: str = "application/json") -> None:
        self._payload = payload
        self.headers = {"content-type": content_type}

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        return self._payload


class _FakeHttp:
    def __init__(self, response: _Response | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.client_kwargs: list[dict[str, Any]] = []
        self._response = response or _Response(_recorded_page())

    def AsyncClient(self, **kwargs: Any):  # noqa: N802 - mirrors httpx
        self.client_kwargs.append(kwargs)
        outer = self

        class _Ctx:
            async def __aenter__(self_inner):
                return self_inner

            async def __aexit__(self_inner, *exc):
                return False

            async def get(self_inner, url, params=None):
                outer.calls.append({"url": url, "params": params})
                return outer._response

        return _Ctx()


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _client(http: _FakeHttp, clock: _Clock) -> NaverProgramClient:
    return NaverProgramClient(http=http, sleep=clock.sleep, clock=clock)


async def test_request_stays_on_the_allowlisted_host_without_redirects() -> None:
    http = _FakeHttp()
    clock = _Clock()
    await _client(http, clock).fetch_page(
        trade_type="KRX",
        market="KOSPI",
        bizdate="20261201",
        period_type="DATE",
        start_idx=0,
    )
    assert (
        http.calls[0]["url"]
        == "https://stock.naver.com/api/domestic/market/trendProgram"
    )
    assert http.calls[0]["params"] == {
        "tradeType": "KRX",
        "krxMarketType": "KOSPI",
        "bizdate": "20261201",
        "startIdx": "0",
        "pageSize": "30",
        "periodType": "DATE",
    }
    assert http.client_kwargs[0]["follow_redirects"] is False


async def test_consecutive_requests_are_paced_to_one_second() -> None:
    http = _FakeHttp()
    clock = _Clock()
    client = _client(http, clock)
    for start in (0, 30):
        await client.fetch_page(
            trade_type="NXT",
            market="KOSDAQ",
            bizdate="20261201",
            period_type="TIME",
            start_idx=start,
        )
    assert clock.sleeps == [pytest.approx(1.0)]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"trade_type": "ALL", "market": "KOSPI", "bizdate": "20261201", "start_idx": 0},
        {"trade_type": "KRX", "market": "KONEX", "bizdate": "20261201", "start_idx": 0},
        {
            "trade_type": "KRX",
            "market": "KOSPI",
            "bizdate": "2026-12-01",
            "start_idx": 0,
        },
        {
            "trade_type": "KRX",
            "market": "KOSPI",
            "bizdate": "20261201",
            "start_idx": 15,
        },
        {
            "trade_type": "KRX",
            "market": "KOSPI",
            "bizdate": "20261201",
            "start_idx": -30,
        },
    ],
)
async def test_invalid_query_fields_are_refused_before_any_request(kwargs) -> None:
    http = _FakeHttp()
    with pytest.raises(ProgramFetchError):
        await _client(http, _Clock()).fetch_page(period_type="DATE", **kwargs)
    assert http.calls == []


async def test_non_json_content_type_is_a_fetch_error_not_empty_data() -> None:
    http = _FakeHttp(_Response({}, content_type="text/html"))
    with pytest.raises(ProgramFetchError, match="not application/json"):
        await _client(http, _Clock()).fetch_page(
            trade_type="KRX",
            market="KOSPI",
            bizdate="20261201",
            period_type="DATE",
            start_idx=0,
        )


async def test_transport_failure_is_wrapped_with_class_name_only() -> None:
    class _Boom(_FakeHttp):
        def AsyncClient(self, **kwargs):  # noqa: N802
            raise OSError("network is unreachable at 10.0.0.1")

    with pytest.raises(ProgramFetchError, match="OSError") as info:
        await _client(_Boom(), _Clock()).fetch_page(
            trade_type="KRX",
            market="KOSPI",
            bizdate="20261201",
            period_type="DATE",
            start_idx=0,
        )
    assert "10.0.0.1" not in str(info.value)


class _Pages:
    """Scripted client: returns the page keyed by startIdx, or an empty page after the script."""

    def __init__(
        self, pages: dict[int, dict[str, Any]] | None = None, *, forever=None
    ) -> None:
        self.pages = pages or {}
        self.forever = forever
        self.starts: list[int] = []

    async def fetch_page(self, *, trade_type, market, bizdate, period_type, start_idx):
        self.starts.append(start_idx)
        if self.forever is not None:
            return self.forever(start_idx)
        return self.pages.get(start_idx, {"content": [], "last": True})


def _time_page(start_idx: int) -> dict[str, Any]:
    seconds = start_idx  # one distinct time bucket per page; start_idx < 86400 in tests
    hhmmss = f"{seconds // 3600:02d}{(seconds % 3600) // 60:02d}{seconds % 60:02d}"
    return {
        "content": [
            {
                "bizdate": "20261201",
                "time": hhmmss,
                "diffBuyAmt": "1",
                "diffSellAmt": "0",
                "diffPureBuyAmt": "1",
                "biDiffBuyAmt": "1",
                "biDiffSellAmt": "0",
                "biDiffPureBuyAmt": "1",
                "totalDiffBuyAmt": "2",
                "totalDiffSellAmt": "0",
                "totalDiffPureBuyAmt": "2",
            }
        ],
        "last": False,
    }


async def test_daily_paging_stops_once_the_bizdate_is_passed() -> None:
    client = _Pages({0: _recorded_page()})
    result = await fetch_target(
        client,
        market="KOSPI",
        venue="KRX",
        period_type="DATE",
        bizdate=date(2026, 11, 30),
        max_pages=20,
    )
    assert client.starts == [0]
    assert result.status == "ok"
    assert result.observed == 1


async def test_absent_bizdate_is_not_found_and_writes_nothing() -> None:
    client = _Pages({0: _recorded_page()})
    result = await fetch_target(
        client,
        market="KOSPI",
        venue="KRX",
        period_type="DATE",
        bizdate=date(2026, 12, 3),
        max_pages=20,
    )
    assert result.status == "not_found"
    assert result.observed == 0
    assert writable_observations([result]) == []
    assert exit_code([result]) == 0


async def test_reaching_max_pages_is_truncated_and_contributes_nothing() -> None:
    client = _Pages(forever=_time_page)
    result = await fetch_target(
        client,
        market="KOSPI",
        venue="KRX",
        period_type="TIME",
        bizdate=date(2026, 12, 1),
        max_pages=3,
    )
    assert result.status == "truncated"
    assert result.observations == []
    assert result.pages == 3
    assert exit_code([result]) == 1


async def test_identical_row_seen_on_two_pages_is_counted_once() -> None:
    client = _Pages({0: _time_page(5), 30: _time_page(5)})
    result = await fetch_target(
        client,
        market="KOSPI",
        venue="KRX",
        period_type="TIME",
        bizdate=date(2026, 12, 1),
        max_pages=3,
    )
    assert result.status == "ok"
    assert result.observed == 1


async def test_conflicting_values_under_one_key_on_two_pages_is_a_fail_closed_error() -> (
    None
):
    changed = _time_page(5)
    changed["content"][0]["diffBuyAmt"] = "2"
    changed["content"][0]["diffPureBuyAmt"] = "2"
    changed["content"][0]["totalDiffBuyAmt"] = "3"
    changed["content"][0]["totalDiffPureBuyAmt"] = "3"
    client = _Pages({0: _time_page(5), 30: changed})
    result = await fetch_target(
        client,
        market="KOSPI",
        venue="KRX",
        period_type="TIME",
        bizdate=date(2026, 12, 1),
        max_pages=3,
    )
    assert result.status == "error"
    assert result.error_class == "ProgramFetchError"
    assert result.observations == []


async def test_all_malformed_rows_is_failed_rows_not_not_found() -> None:
    bad = {"content": [{"bizdate": "20261201", "diffBuyAmt": "1"}], "last": True}
    client = _Pages({0: bad})
    result = await fetch_target(
        client,
        market="KOSDAQ",
        venue="NXT",
        period_type="DATE",
        bizdate=date(2026, 12, 1),
        max_pages=5,
    )
    assert result.status == "failed_rows"
    assert result.rejected == {"field_missing:diffSellAmt": 1}
    assert exit_code([result]) == 1


async def test_failed_target_does_not_block_other_targets_from_being_written() -> None:
    class _OneMarketDown(_Pages):
        async def fetch_page(
            self, *, trade_type, market, bizdate, period_type, start_idx
        ):
            if market == "KOSDAQ":
                raise ProgramFetchError(
                    "Naver program request failed: TimeoutException"
                )
            return await super().fetch_page(
                trade_type=trade_type,
                market=market,
                bizdate=bizdate,
                period_type=period_type,
                start_idx=start_idx,
            )

    results = await collect_bizdate(
        _OneMarketDown({0: _recorded_page()}),
        bizdate=date(2026, 12, 1),
        markets=("KOSPI", "KOSDAQ"),
        venues=("KRX",),
        periods=("DATE",),
        max_pages=5,
        clock=lambda: datetime(2026, 12, 2, 1, tzinfo=UTC),
    )
    by_market = {r.market: r for r in results}
    assert by_market["KOSDAQ"].status == "error"
    assert by_market["KOSDAQ"].error_class == "ProgramFetchError"
    written = writable_observations(results)
    assert [obs.market for obs, _received in written] == ["KOSPI"]
    assert exit_code(results) == 1


async def test_collect_rejects_unknown_market_or_period_before_fetching() -> None:
    client = _Pages()
    with pytest.raises(ValueError):
        await collect_bizdate(client, bizdate=date(2026, 12, 1), markets=("KONEX",))
    with pytest.raises(ValueError):
        await collect_bizdate(client, bizdate=date(2026, 12, 1), periods=("HOUR",))
    assert client.starts == []


async def test_time_request_for_a_past_bizdate_is_not_found_not_stored() -> None:
    probe = json.loads(
        (FIXTURES / "trend_program_time_krx_kospi_probe_20261202.json").read_text()
    )
    probe.pop("_source", None)
    probe["last"] = True
    client = _Pages({0: probe})
    result = await fetch_target(
        client,
        market="KOSPI",
        venue="KRX",
        period_type="TIME",
        bizdate=date(2026, 12, 1),
        max_pages=5,
    )
    assert result.status == "not_found"
    assert result.observed == 0
    assert writable_observations([result]) == []
