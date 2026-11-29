from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import UTC, date, datetime

import pandas as pd
import pytest

from research.binance_archive.archive import (
    BinanceArchiveError,
    _append_manifest,
    _manifest_records,
    fetch_archives,
)
from research.binance_archive.reader import read_klines_1m
from research.crypto_universe.public_http import (
    DisallowedUrlError,
    FetchResponse,
    check_url,
    make_urllib_fetch,
)


def _zip_bytes(rows: list[str], *, member: str = "fixture.csv") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(member, "\n".join(rows) + "\n")
    return buffer.getvalue()


def _kline(timestamp: int, close: str = "101.5") -> str:
    return f"{timestamp},100,102,99,{close},12,1700000000000,1210.5,3,0,0,0"


class FakeFetch:
    def __init__(
        self,
        payload: bytes,
        *,
        checksum: str | None = None,
        unavailable_paths: tuple[str, ...] = (),
    ) -> None:
        self.payload = payload
        self.checksum = checksum or hashlib.sha256(payload).hexdigest()
        self.unavailable_paths = unavailable_paths
        self.urls: list[str] = []

    def __call__(self, url: str) -> FetchResponse:
        self.urls.append(url)
        if any(path in url for path in self.unavailable_paths):
            return FetchResponse(404, b"")
        if url.endswith(".CHECKSUM"):
            return FetchResponse(200, self.checksum.encode())
        return FetchResponse(200, self.payload)


def test_checksum_mismatch_is_refused_without_publishing(tmp_path) -> None:
    body = _zip_bytes([_kline(1735689600000000)])
    fetch = FakeFetch(body, checksum="0" * 64)

    with pytest.raises(BinanceArchiveError, match="checksum mismatch"):
        fetch_archives(
            tmp_path,
            ["BTCUSDT"],
            "2025-01",
            "2025-01",
            ["klines_1m"],
            fetch=fetch,
            today_utc=date(2026, 11, 29),
        )

    assert not list(tmp_path.rglob("*.zip"))
    assert len(fetch.urls) == 2


def test_unknown_host_is_refused_before_opening_network(monkeypatch) -> None:
    opened: list[str] = []

    class Opener:
        def open(self, request, timeout):  # noqa: ANN001
            opened.append(request.full_url)
            raise AssertionError("network must not open")

    monkeypatch.setattr("urllib.request.build_opener", lambda *args: Opener())
    with pytest.raises(DisallowedUrlError, match="host not allowlisted"):
        make_urllib_fetch()(
            "https://evil.example/data/spot/monthly/klines/BTCUSDT/1m/a.zip"
        )
    assert opened == []


def test_public_allowlist_admits_required_archive_paths_only() -> None:
    check_url(
        "https://data.binance.vision/data/spot/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-01.zip.CHECKSUM"
    )
    check_url(
        "https://data.binance.vision/data/spot/monthly/aggTrades/BTCUSDT/BTCUSDT-aggTrades-2025-01.zip"
    )
    check_url(
        "https://data.binance.vision/data/futures/um/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2025-01.zip"
    )
    with pytest.raises(DisallowedUrlError):
        check_url(
            "https://data.binance.vision/data/spot/monthly/trades/BTCUSDT/file.zip"
        )


def test_rerun_does_not_fetch_published_archive_again(tmp_path) -> None:
    body = _zip_bytes([_kline(1735689600000000)])
    fetch = FakeFetch(body)
    first = fetch_archives(
        tmp_path,
        ["BTCUSDT"],
        "2025-01",
        "2025-01",
        ["klines_1m"],
        fetch=fetch,
        today_utc=date(2026, 11, 29),
    )
    requests_after_first_run = list(fetch.urls)
    second = fetch_archives(
        tmp_path,
        ["BTCUSDT"],
        "2025-01",
        "2025-01",
        ["klines_1m"],
        fetch=fetch,
        today_utc=date(2026, 11, 29),
    )

    assert first[0].action == "downloaded"
    assert second[0].action == "already_present"
    assert fetch.urls == requests_after_first_run
    assert len((tmp_path / "binance" / "manifest.jsonl").read_text().splitlines()) == 1


def test_current_month_klines_use_immutable_daily_files(tmp_path) -> None:
    body = _zip_bytes([_kline(1735689600000000)])
    fetch = FakeFetch(body)
    results = fetch_archives(
        tmp_path,
        ["BTCUSDT"],
        "2025-01",
        "2025-01",
        ["klines_1m"],
        fetch=fetch,
        today_utc=date(2025, 1, 3),
    )

    assert [item.path.name for item in results] == ["2025-01-01.zip", "2025-01-02.zip"]
    assert all(
        "/daily/klines/" in url for url in fetch.urls if not url.endswith(".CHECKSUM")
    )


def test_current_month_all_kinds_defer_monthly_only_shards(tmp_path) -> None:
    body = _zip_bytes([_kline(1735689600000000)])
    fetch = FakeFetch(
        body,
        unavailable_paths=("/monthly/aggTrades/", "/monthly/fundingRate/"),
    )
    results = fetch_archives(
        tmp_path,
        ["BTCUSDT"],
        "2025-01",
        "2025-01",
        ["klines_1m", "aggTrades", "fundingRate"],
        fetch=fetch,
        today_utc=date(2025, 1, 3),
    )

    assert [item.action for item in results] == [
        "downloaded",
        "downloaded",
        "deferred",
        "deferred",
    ]
    assert all("/daily/klines/" in url for url in fetch.urls)
    assert len(fetch.urls) == 4


def test_recent_monthly_gap_falls_back_to_daily_klines(tmp_path) -> None:
    body = _zip_bytes([_kline(1735689600000000)])
    fetch = FakeFetch(body)
    results = fetch_archives(
        tmp_path,
        ["BTCUSDT"],
        "2025-01",
        "2025-01",
        ["klines_1m", "fundingRate"],
        fetch=fetch,
        today_utc=date(2025, 2, 2),  # before February's first Monday
    )

    assert len(results) == 32  # January's 31 daily files plus deferred funding.
    assert results[-1].action == "deferred"
    assert all("/daily/klines/" in url for url in fetch.urls)
    assert len(fetch.urls) == 31 * 2


def test_manifest_append_delimits_a_torn_tail(tmp_path) -> None:
    manifest = tmp_path / "binance" / "manifest.jsonl"
    manifest.parent.mkdir(parents=True)
    manifest.write_bytes(b'{"broken":')
    _append_manifest(
        manifest,
        {"path": "binance/klines_1m/BTCUSDT/2025-01.zip", "sha256": "abc"},
    )

    assert len(manifest.read_bytes().splitlines()) == 2
    assert "binance/klines_1m/BTCUSDT/2025-01.zip" in _manifest_records(manifest)


def test_reader_normalizes_microseconds_and_returns_requested_fields(tmp_path) -> None:
    body = _zip_bytes(
        [
            _kline(1735689600000000),
            _kline(1735689660000000, "102.5"),
        ]
    )
    fetch_archives(
        tmp_path,
        ["BTCUSDT"],
        "2025-01",
        "2025-01",
        ["klines_1m"],
        fetch=FakeFetch(body),
        today_utc=date(2026, 11, 29),
    )

    frame = read_klines_1m(
        tmp_path,
        "BTCUSDT",
        datetime(2025, 1, 1, tzinfo=UTC),
        datetime(2025, 1, 1, 0, 1, tzinfo=UTC),
    )

    assert list(frame.columns) == [
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
        "trades",
    ]
    assert frame["open_time"].tolist() == [pd.Timestamp("2025-01-01T00:00:00Z")]
    assert str(frame["open_time"].dtype).endswith(", UTC]")
    assert frame.loc[0, "close"] == "101.5"
    assert frame.loc[0, "quote_volume"] == "1210.5"
    assert frame.loc[0, "trades"] == 3


def test_manifest_contains_archive_provenance_and_reader_checks_hash(tmp_path) -> None:
    body = _zip_bytes([_kline(1735689600000000)])
    published = fetch_archives(
        tmp_path,
        ["BTCUSDT"],
        "2025-01",
        "2025-01",
        ["klines_1m"],
        fetch=FakeFetch(body),
        today_utc=date(2026, 11, 29),
    )[0]
    row = json.loads((tmp_path / "binance" / "manifest.jsonl").read_text())

    assert row["url"].endswith("BTCUSDT-1m-2025-01.zip")
    assert row["sha256"] == published.sha256
    assert row["bytes"] == len(body)
    assert row["rows"] == 1
    assert row["fetched_at"]
    published.path.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="does not match manifest"):
        read_klines_1m(tmp_path, "BTCUSDT", "2025-01-01", "2025-01-02")


def test_reader_ignores_unmanifested_shards_outside_requested_range(tmp_path) -> None:
    body = _zip_bytes([_kline(1735689600000000)])
    fetch_archives(
        tmp_path,
        ["BTCUSDT"],
        "2025-01",
        "2025-01",
        ["klines_1m"],
        fetch=FakeFetch(body),
        today_utc=date(2026, 11, 29),
    )
    irrelevant = tmp_path / "binance" / "klines_1m" / "BTCUSDT" / "2025-11.zip"
    irrelevant.write_bytes(b"interrupted publication")

    frame = read_klines_1m(tmp_path, "BTCUSDT", "2025-01-01", "2025-01-02")

    assert len(frame) == 1
    assert frame.loc[0, "open_time"] == pd.Timestamp("2025-01-01T00:00:00Z")
