"""Fetch allow-list, read-only SQL guard and renderer (hk 8591). No network, no database."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from research.btc_1205_replay import fetch as F
from research.btc_1205_replay import render as R
from research.btc_1205_replay import stored as S
from research.crypto_universe.public_http import (
    DisallowedUrlError,
    FetchResponse,
    check_url,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://api.upbit.com/v1/orders",
        "https://api.upbit.com/v1/accounts",
        "https://api.upbit.com/v1/candles/days?market=KRW-BTC",
        "https://api.upbit.com/v1/trades/ticks?market=KRW-BTC",
        "https://data-api.binance.vision/api/v3/order",
        "https://api.binance.com/api/v3/klines",
        "http://api.upbit.com/v1/candles/minutes/1",
    ],
)
def test_only_the_bar_endpoints_are_reachable(url: str) -> None:
    with pytest.raises(DisallowedUrlError):
        check_url(url, F.ENDPOINTS)


def test_the_bar_urls_pass_the_allow_list() -> None:
    to = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    assert "candles/minutes/15" in F.upbit_url("KRW-BTC", 15, to)
    assert "klines" in F.binance_url("BTCUSDT", to, to + timedelta(hours=1))


def _candle(open_utc: datetime, unit: int = 1) -> dict:
    return {
        "market": "KRW-BTC",
        "candle_date_time_utc": open_utc.strftime("%Y-%m-%dT%H:%M:%S"),
        "opening_price": 100.0,
        "high_price": 110.0,
        "low_price": 90.0,
        "trade_price": 105.0,
        "timestamp": 1796000000000,
        "candle_acc_trade_price": 1000.0,
        "candle_acc_trade_volume": 10.0,
        "unit": unit,
    }


def test_pagination_walks_back_with_to_and_keeps_only_the_window() -> None:
    start = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)
    end = start + timedelta(minutes=450)
    universe = [start + timedelta(minutes=i) for i in range(450)]
    calls: list[str] = []

    def fake(url: str) -> FetchResponse:
        calls.append(url)
        to_s = url.split("to=")[1].split("&")[0].replace("%3A", ":")
        to = datetime.strptime(to_s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        page = [t for t in reversed(universe) if t < to][: F.UPBIT_PAGE]
        return FetchResponse(200, json.dumps([_candle(t) for t in page]).encode())

    bars, hashes = F.fetch_upbit(fake, "KRW-BTC", 1, start, end, sleep=lambda _s: None)
    assert [b.open_utc for b in bars] == universe
    assert len(hashes) == len(calls) == 3
    assert bars[0].close == 105 and bars[0].last_tick_stored_ms == 1796000000000


def test_an_http_error_or_a_wrong_market_is_a_fetch_error_not_empty_data() -> None:
    start = datetime(2026, 12, 5, tzinfo=UTC)
    with pytest.raises(F.FetchError):
        F.fetch_upbit(
            lambda _u: FetchResponse(429, b""),
            "KRW-BTC",
            1,
            start,
            start + timedelta(hours=1),
            sleep=lambda _s: None,
        )
    bad = _candle(start)
    bad["market"] = "KRW-ETH"
    with pytest.raises(F.FetchError):
        F.parse_upbit_page("KRW-BTC", 1, json.dumps([bad]).encode())


def test_every_stored_query_is_a_single_select_and_writes_are_refused() -> None:
    for name, sql in S.QUERIES.items():
        assert S.check_select(sql), name
    for bad in (
        "UPDATE public.level_plans SET state = 'x'",
        "SELECT 1; DELETE FROM public.level_plans",
        "WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x",
        "INSERT INTO t VALUES (1)",
        "SELECT pg_sleep(1); COMMIT",
        "SET default_transaction_read_only = off",
    ):
        with pytest.raises(S.UnsafeSql):
            S.check_select(bad)


def test_a_quoted_word_does_not_trip_the_guard_and_output_parses() -> None:
    assert S.check_select("SELECT 'set' AS w, 1")
    out = 'BEGIN\nSET\n[{"a": 1}]\nCOMMIT\n'
    assert S.parse_json_output(out) == [{"a": 1}]
    with pytest.raises(ValueError):
        S.parse_json_output("BEGIN\nCOMMIT\n")


def test_a_failing_source_is_recorded_as_unavailable_not_dropped() -> None:
    def run(sql: str) -> str:
        if "level_plan_batches" in sql:
            raise RuntimeError("relation does not exist")
        return "[]"

    got = S.pull(run, ["level_plans", "notices"])
    assert got["level_plans"].startswith("unavailable")
    assert got["notices"] == []


def test_renderers_escape_pipes_and_keep_unknown_text() -> None:
    assert R.md_table(["a"], [["x|y"]]).endswith("| x\\|y |")
    assert R.won("UNKNOWN: x") == "UNKNOWN: x"
    assert R.won("58485000.000") == "58,485,000"
    assert R.pct(None) == "—" and R.pct(0.0123) == "1.23%"


def test_repro_tables_render_the_sparse_rows_the_builder_emits() -> None:
    from datetime import timedelta

    from research.btc_1205_replay import render as R
    from research.btc_1205_replay import table as T

    # a deciding candle with a stored receipt but no scoring run, plan, holding or book
    start = T.MOMENTS[0].bar_open
    b = F.Bar(
        start.astimezone(UTC),
        *(Decimal(v) for v in ("10", "11", "9", "10", "1", "1")),
        1,
    )
    stored = {
        "candles_1m": [
            {
                "time": b.open_utc.isoformat(),
                "open": 10,
                "high": 11,
                "low": 9,
                "close": 10,
                "source": "x",
                "ingested_at": (b.open_utc + timedelta(minutes=1)).isoformat(),
                "source_event_at": (b.open_utc + timedelta(minutes=1)).isoformat(),
            }
        ],
        "level_plans": [],
        "scoring_runs": [],
        "exec_candidate_snapshots": [],
        "holdings": [],
        "live_orders": [],
        "proposals": [],
        "notices": [],
    }
    rows = T.build_table([b], [], stored, moments=(T.MOMENTS[0],))
    text = "\n".join(R.repro_tables(rows).values())
    assert text.count("UNKNOWN") >= 4
    # a row whose deciding candle is absent entirely also renders
    rows = T.build_table([], [], {**stored, "candles_1m": []}, moments=(T.MOMENTS[0],))
    assert "UNKNOWN" in "\n".join(R.repro_tables(rows).values())


def _fills_file(tmp_path, **over):
    import hashlib as h
    import json as j

    from research.btc_1205_replay import cli as C

    payload = {
        "data_kind": "unsealed_recordings",
        "meta": {
            "days_read": ["2026-11-16", "2026-11-17"],
            "recording_sha256": {"2026-11-16": "a" * 64, "2026-11-17": "b" * 64},
        },
        "taker_half_spread_bp_median": "1.05",
        "rows": [
            {"dist_bp": 25, "n_reach_through": 10, "mean_fraction_given_through": 1.0}
        ],
    }
    payload.update(over)
    payload["integrity_sha256"] = C._integrity(payload)
    del h
    path = tmp_path / "f.json"
    path.write_text(j.dumps(payload))
    return C, path


def test_conversions_accept_only_a_verified_unsealed_fills_run(tmp_path) -> None:
    C, path = _fills_file(tmp_path)
    conv, slip, source = C.conversions(path)
    assert source == "unsealed_recordings" and conv["through"] == Decimal(1)
    # a figure edited after the run no longer matches its digest
    edited = json.loads(path.read_text())
    edited["rows"][0]["mean_fraction_given_through"] = 0.5
    path.write_text(json.dumps(edited))
    with pytest.raises(ValueError, match="integrity"):
        C.conversions(path)


def test_a_fills_file_that_read_a_sealed_day_is_refused_even_with_a_valid_digest(
    tmp_path,
) -> None:
    from research.btc_1205_replay import sealed

    C, path = _fills_file(
        tmp_path,
        meta={
            "days_read": ["2026-11-29", "2026-12-05"],
            "recording_sha256": {"2026-11-29": "a" * 64, "2026-12-05": "b" * 64},
        },
    )
    with pytest.raises(sealed.SealedWindowError):
        C.conversions(path)


def test_a_foreign_conversions_file_is_refused_or_labelled_synthetic(tmp_path) -> None:
    C, path = _fills_file(tmp_path, data_kind="whatever")
    with pytest.raises(ValueError, match="unsealed recordings"):
        C.conversions(path)
    _, _, source = C.conversions(path, synthetic=True)
    assert source == "synthetic"
