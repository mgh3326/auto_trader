import json
from datetime import UTC, datetime

import pytest

from research.crypto_universe.public_http import FetchResponse
from research.upbit_data_recon import fetch as F
from research.upbit_data_recon.public_http import (
    ENDPOINTS,
    DisallowedUrlError,
    check_url,
)


def _candle(minute: int) -> dict:
    ts = datetime.fromtimestamp(minute * 60, UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return {"candle_date_time_utc": ts, "trade_price": 1.5}


def test_pages_back_until_start_and_keeps_exact_numbers():
    base = 29_000_000  # epoch minutes
    calls: list[str] = []

    def fetch(url: str) -> FetchResponse:
        calls.append(url)
        if len(calls) == 1:
            page = [_candle(base + i) for i in range(299, 99, -1)]
        else:
            page = [_candle(base + i) for i in range(99, -1, -1)]
        return FetchResponse(200, json.dumps(page).encode().replace(b"1.5", b"1.50"))

    start = datetime.fromtimestamp(base * 60 + 60 * 50, UTC)
    end = datetime.fromtimestamp((base + 300) * 60, UTC)
    rows, hashes = F.fetch_upbit_candles(
        fetch, "KRW-BTC", "1m", start, end, sleep=lambda _s: None
    )
    assert len(calls) == 2 and len(hashes) == 2
    assert rows[0]["candle_date_time_utc"] < rows[-1]["candle_date_time_utc"]
    assert (
        len(rows) == 250 and rows[0]["trade_price"] == "1.50"
    )  # kept as text, not float


def test_http_error_is_raised_not_swallowed():
    with pytest.raises(F.FetchError):
        F.fetch_upbit_candles(
            lambda _u: FetchResponse(500, b""),
            "KRW-BTC",
            "1d",
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 2, tzinfo=UTC),
            sleep=lambda _s: None,
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://api.upbit.com/v1/orders",
        "https://api.upbit.com/v1/accounts",
        "https://fapi.binance.com/fapi/v1/order",
        "https://fapi.binance.com/fapi/v2/account",
        "http://api.upbit.com/v1/candles/days",
        "https://api.bithumb.com/v1/candles/days",
    ],
)
def test_allowlist_refuses_order_account_and_other_hosts(url):
    with pytest.raises(DisallowedUrlError):
        check_url(url, ENDPOINTS)


def test_allowlist_accepts_the_public_paths_used():
    for url in (
        "https://api.upbit.com/v1/candles/minutes/1?market=KRW-BTC",
        "https://fapi.binance.com/futures/data/openInterestHist?symbol=BTCUSDT",
    ):
        check_url(url, ENDPOINTS)


def test_pull_writes_manifest_with_fake_fetch(tmp_path, monkeypatch):
    from research.upbit_data_recon import pull

    monkeypatch.setattr(
        pull, "make_fetch", lambda: lambda _u: FetchResponse(200, b"[]")
    )
    monkeypatch.setattr("sys.argv", ["pull", "--out", str(tmp_path)])
    assert pull.main() == 0
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert len(manifest) == 30 and all(v[0] == 0 for v in manifest.values())
    assert (tmp_path / "KRW-LINK.1m.json").exists() and (
        tmp_path / "LINKUSDT.oi1h.json"
    ).exists()
