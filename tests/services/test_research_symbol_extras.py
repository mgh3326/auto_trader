import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.services import research_symbol_extras as extras
from app.services.brokers.toss.client import TossReadClient
from app.services.fnguide_consensus.client import FnguideClient
from app.services.kr_short_credit.reader import LatestSeries
from app.services.kr_short_credit.view import KrShortCreditReadView

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
NOW = datetime(2026, 7, 16, 8, tzinfo=UTC)
DAY = NOW.date()
SYMBOL = "005930"
ROOT = Path(__file__).resolve().parents[1]


def _fundamental(page, day=DAY):
    return {
        "page": page,
        "observed_date": day.isoformat(),
        "fetched_at": NOW.isoformat(),
        "items": [{"item": "EPS"}],
    }


def _short(day=DAY):
    return {
        "series": "short_selling",
        "trade_date": day.isoformat(),
        "provider_updated_at": NOW.isoformat(),
        "values": {"short_selling_volume": None},
    }


@asynccontextmanager
async def _session():
    yield object()


async def test_fresh_stored_parts_make_no_provider_calls(monkeypatch):
    fundamentals = [_fundamental(page) for page in extras.PAGES]
    short = [_short()]
    monkeypatch.setattr(
        extras, "_read_fundamentals", AsyncMock(return_value=fundamentals)
    )
    monkeypatch.setattr(extras, "_read_short_credit", AsyncMock(return_value=short))
    fn = Mock()
    toss = Mock()
    monkeypatch.setattr(extras, "FnguideClient", fn)
    monkeypatch.setattr(extras, "build_read_view", toss)

    (
        (fundamentals_part, fn_calls),
        (short_part, toss_calls),
    ) = await extras.read_symbol_extras(SYMBOL, "kr", NOW)

    assert (fundamentals_part.status, short_part.status) == ("ok", "ok")
    assert (fundamentals_part.items, short_part.items) == (fundamentals, short)
    assert (fn_calls, toss_calls) == (0, 0)
    fn.assert_not_called()
    toss.assert_not_called()


async def test_missing_parts_fetch_only_symbol_use_writers_and_reread(monkeypatch):
    fundamentals = [_fundamental(page) for page in ("Invest", "Finance")]
    short = {}
    fn_requests, toss_requests = [], []

    def fn_response(request):
        fn_requests.append(request.url)
        if len(fn_requests) == 1:
            return httpx.Response(503)
        html = ROOT / "services/fnguide_consensus/fixtures/005930_consensus.html"
        return httpx.Response(200, text=html.read_text().replace("724900", SYMBOL))

    async def write_page(page):
        assert page.symbol == SYMBOL
        assert page.observed_date == DAY
        assert page.status == "parsed"
        fundamentals.append(_fundamental(page.page))

    monkeypatch.setattr(
        extras,
        "FnguideClient",
        lambda **kwargs: FnguideClient(
            transport=httpx.MockTransport(fn_response),
            min_interval=0,
            sleep=AsyncMock(),
            **kwargs,
        ),
    )
    writer = AsyncMock(side_effect=write_page)
    monkeypatch.setattr(
        extras, "FnguideSnapshotWriter", lambda _: SimpleNamespace(write_page=writer)
    )
    monkeypatch.setattr(
        extras,
        "_read_fundamentals",
        AsyncMock(side_effect=lambda *_: list(fundamentals)),
    )

    def toss_response(request):
        toss_requests.append(request.url)
        # Retry the first trend request at the real Toss send boundary.
        if len(toss_requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        name = request.url.path.rsplit("/", 1)[-1].replace("-", "_")
        path = ROOT / f"fixtures/kr_short_credit/{name}_page1.json"
        return httpx.Response(200, json=json.loads(path.read_text()))

    def build_view(*, on_send):
        client = TossReadClient(
            token_manager=SimpleNamespace(
                get_access_token=AsyncMock(return_value="test")
            ),
            transport=httpx.MockTransport(toss_response),
            rate_limiter=SimpleNamespace(acquire=AsyncMock()),
            publish_error_signals=False,
        )
        client.observe_requests(on_send)
        return KrShortCreditReadView(client)

    async def write_short(_session, rows):
        row = rows.short_selling[0]
        assert row["symbol"] == SYMBOL
        assert row["trade_date"] == DAY
        short["short_selling"] = LatestSeries(
            "short_selling",
            row["trade_date"],
            row["provider_updated_at"],
            {"short_selling_volume": str(row["short_selling_volume"]), "missing": None},
            {},
        )
        assert rows.securities_lending and len(rows.credit_trades) == 4
        return rows.counts()

    monkeypatch.setattr(
        extras, "AsyncSessionLocal", Mock(side_effect=_session, begin=_session)
    )
    monkeypatch.setattr(extras, "build_read_view", build_view)
    insert = AsyncMock(side_effect=write_short)
    monkeypatch.setattr(extras, "insert_symbol_rows", insert)
    monkeypatch.setattr(
        extras,
        "read_latest_short_credit",
        AsyncMock(side_effect=lambda *_: dict(short)),
    )

    (
        (fundamentals_part, fn_calls),
        (short_part, toss_calls),
    ) = await extras.read_symbol_extras(SYMBOL, "kr", NOW)

    assert (fundamentals_part.status, short_part.status) == ("ok", "ok")
    assert (fn_calls, toss_calls) == (2, 4)
    assert all(
        url.path == "/CompanyInfo/Consensus" and url.params["cmp_cd"] == SYMBOL
        for url in fn_requests
    )
    assert all(SYMBOL in url.path for url in toss_requests)
    assert writer.await_count == insert.await_count == 1
    assert short_part.items[0]["trade_date"] == "2026-07-16"
    assert short_part.items[0]["values"] == {
        "short_selling_volume": "512300",
        "missing": None,
    }


@pytest.mark.parametrize("stored", [True, False])
async def test_failed_refresh_keeps_storage_and_exception_class(monkeypatch, stored):
    fundamentals = [_fundamental("Consensus", date(2026, 7, 14))] if stored else []
    short = [_short(date(2026, 7, 14))] if stored else []
    monkeypatch.setattr(
        extras, "_read_fundamentals", AsyncMock(return_value=fundamentals)
    )
    monkeypatch.setattr(extras, "_read_short_credit", AsyncMock(return_value=short))

    async def failed(*args):
        args[-1]()
        raise LookupError("provider details")

    monkeypatch.setattr(extras, "_refresh_fundamentals", failed)
    monkeypatch.setattr(extras, "_refresh_short_credit", failed)
    result = await extras.read_symbol_extras(SYMBOL, "kr", NOW)
    for (part, calls), items in zip(result, (fundamentals, short), strict=True):
        assert part.status == ("stale" if stored else "not_confirmed")
        assert part.items == items
        assert part.error_class == "LookupError"
        assert calls == 1


async def test_parallel_timeouts_keep_initial_rows_and_count_started_sends(monkeypatch):
    monkeypatch.setattr(extras, "PART_TIMEOUT_SECONDS", 0.05)
    fundamentals = [_fundamental("Consensus", date(2026, 7, 14))]
    monkeypatch.setattr(
        extras, "_read_fundamentals", AsyncMock(return_value=fundamentals)
    )
    monkeypatch.setattr(extras, "_read_short_credit", AsyncMock(return_value=[]))
    both_started = asyncio.Event()
    sends = 0

    async def slow(*args):
        nonlocal sends
        args[-1]()
        sends += 1
        if sends == 2:
            both_started.set()
        await asyncio.Future()

    monkeypatch.setattr(extras, "_refresh_fundamentals", slow)
    monkeypatch.setattr(extras, "_refresh_short_credit", slow)
    (fn, fn_calls), (short, short_calls) = await extras.read_symbol_extras(
        SYMBOL, "kr", NOW
    )
    assert both_started.is_set()
    assert (fn.status, fn.items, fn.error_class, fn_calls) == (
        "stale",
        fundamentals,
        "TimeoutError",
        1,
    )
    assert (short.status, short.error_class, short_calls) == (
        "not_confirmed",
        "TimeoutError",
        1,
    )


@pytest.mark.parametrize(
    ("now", "settled"),
    [
        (datetime(2026, 7, 16, 1, tzinfo=UTC), date(2026, 7, 15)),
        (NOW, DAY),
        (datetime(2026, 7, 17, 8, tzinfo=UTC), DAY),  # KRX holiday override
        (datetime(2026, 7, 18, 8, tzinfo=UTC), DAY),
    ],
)
async def test_settled_krx_session_handles_close_weekends_and_holidays(now, settled):
    assert extras._last_settled_session(now, now.date()) == settled
