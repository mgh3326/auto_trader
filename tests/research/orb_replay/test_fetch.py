"""Alpaca SIP fetch contract on a mock transport (no network)."""

from __future__ import annotations

from datetime import date, time
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from research.orb_replay.fetch import (
    ALLOWED_HOST,
    KEY_ENV,
    SECRET_ENV,
    FetchError,
    MissingCredentials,
    assert_allowed_url,
    fetch_session_bars,
    load_credentials,
    parse_bar,
    session_window_utc,
)
from research.orb_replay.rules import ET

DAY = date(2026, 6, 1)
KEY = "key-id-sentinel-value"
SECRET = "secret-sentinel-value"


def _row(t: str, close: float = 101.25) -> dict:
    return {"t": t, "o": 100, "h": 101.5, "l": 99.5, "c": close, "v": 12345}


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def _fetch(handler, symbols=("NVDA", "QQQ")) -> dict:
    with _client(handler) as client:
        return fetch_session_bars(
            client,
            symbols=symbols,
            session_date=DAY,
            key_id=KEY,
            secret=SECRET,
        )


def _fetch_window(handler, *, start_et: time, end_et: time) -> dict:
    with _client(handler) as client:
        return fetch_session_bars(
            client,
            symbols=("SPY", "QQQ"),
            session_date=DAY,
            key_id=KEY,
            secret=SECRET,
            start_et=start_et,
            end_et=end_et,
        )


def test_pages_follow_next_page_token_and_send_the_contract_params() -> None:
    seen: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == ALLOWED_HOST
        params = parse_qs(urlsplit(str(request.url)).query)
        seen.append(params)
        assert request.headers["APCA-API-KEY-ID"] == KEY
        if "page_token" not in params:
            body = {
                "bars": {"NVDA": [_row("2026-06-01T13:30:00Z")]},
                "next_page_token": "page-2",
            }
        else:
            assert params["page_token"] == ["page-2"]
            body = {
                "bars": {
                    "NVDA": [_row("2026-06-01T13:31:00Z")],
                    "QQQ": [_row("2026-06-01T13:30:00Z")],
                },
                "next_page_token": None,
            }
        return httpx.Response(200, json=body)

    result = _fetch(handler)

    assert len(seen) == 2
    first = seen[0]
    assert first["feed"] == ["sip"]
    assert first["adjustment"] == ["raw"]
    assert first["timeframe"] == ["1Min"]
    assert first["symbols"] == ["NVDA,QQQ"]
    assert first["start"] == ["2026-06-01T13:30:00Z"]
    assert first["end"] == ["2026-06-01T14:01:00Z"]
    assert len(result["NVDA"]) == 2
    assert [bar.start.strftime("%H:%M") for bar in result["NVDA"]] == ["09:30", "09:31"]
    assert len(result["QQQ"]) == 1


def test_prices_are_exact_decimals_not_floats() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # The raw text carries an exact price; the parser must keep it as text.
        text = (
            '{"bars":{"NVDA":[{"t":"2026-06-01T13:30:00Z","o":100.10,'
            '"h":101.5,"l":99.5,"c":100.30,"v":7}]},"next_page_token":null}'
        )
        return httpx.Response(
            200, content=text.encode(), headers={"content-type": "application/json"}
        )

    bar = _fetch(handler)["NVDA"][0]

    assert bar.open == Decimal("100.10")
    assert bar.close == Decimal("100.30")
    assert isinstance(bar.open, Decimal)


def test_non_200_refuses_without_echoing_the_body_or_the_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text=f"forbidden {KEY} {SECRET}")

    with pytest.raises(FetchError) as caught:
        _fetch(handler)

    message = str(caught.value)
    assert "HTTP 403" in message
    assert KEY not in message
    assert SECRET not in message


def test_redirect_is_refused_not_followed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://example.invalid/"})

    with pytest.raises(FetchError, match="HTTP 302"):
        _fetch(handler)


def test_repeated_page_token_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"bars": {}, "next_page_token": "same"})

    with pytest.raises(FetchError, match="pagination"):
        _fetch(handler)


def test_malformed_bar_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        bad = {"t": "2026-06-01T13:30:00Z", "o": 1, "h": 2, "l": 1}  # no close
        return httpx.Response(
            200, json={"bars": {"NVDA": [bad]}, "next_page_token": None}
        )

    with pytest.raises(FetchError, match="field c"):
        _fetch(handler)


def test_bar_must_start_on_a_whole_minute_with_a_timezone() -> None:
    with pytest.raises(FetchError):
        parse_bar({"t": "2026-06-01T13:30:30Z", "o": 1, "h": 1, "l": 1, "c": 1})
    with pytest.raises(FetchError):
        parse_bar({"t": "2026-06-01T09:30:00", "o": 1, "h": 1, "l": 1, "c": 1})


def test_parse_bar_converts_the_start_to_eastern_time() -> None:
    bar = parse_bar(
        {"t": "2026-06-01T13:30:00Z", "o": 1, "h": 2, "l": 1, "c": 2, "v": 3}
    )

    assert bar.start.tzinfo is not None
    assert bar.start.astimezone(ET).strftime("%H:%M") == "09:30"
    assert bar.volume == Decimal(3)


def test_session_window_is_utc_and_follows_daylight_time() -> None:
    summer = session_window_utc(date(2026, 6, 1))
    winter = session_window_utc(date(2026, 11, 2))

    assert summer == ("2026-06-01T13:30:00Z", "2026-06-01T14:01:00Z")
    assert winter == ("2026-11-02T14:30:00Z", "2026-11-02T15:01:00Z")


def test_close_window_is_half_open_and_follows_daylight_time() -> None:
    summer = session_window_utc(date(2026, 6, 1), start_et=time(15), end_et=time(16))
    winter = session_window_utc(date(2026, 11, 2), start_et=time(15), end_et=time(16))

    assert summer == ("2026-06-01T19:00:00Z", "2026-06-01T20:00:00Z")
    assert winter == ("2026-11-02T20:00:00Z", "2026-11-02T21:00:00Z")


def test_close_window_is_passed_to_alpaca_without_changing_feed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        params = parse_qs(urlsplit(str(request.url)).query)
        assert params["start"] == ["2026-06-01T19:00:00Z"]
        assert params["end"] == ["2026-06-01T20:00:00Z"]
        assert params["feed"] == ["sip"]
        assert params["adjustment"] == ["raw"]
        assert params["timeframe"] == ["1Min"]
        return httpx.Response(200, json={"bars": {}, "next_page_token": None})

    assert _fetch_window(handler, start_et=time(15), end_et=time(16)) == {
        "SPY": [],
        "QQQ": [],
    }


@pytest.mark.parametrize(
    ("start_et", "end_et"),
    [
        (time(16), time(15)),
        (time(15, 0, 1), time(16)),
        (time(15, tzinfo=ET), time(16)),
    ],
)
def test_session_window_rejects_invalid_et_bounds(start_et, end_et) -> None:
    with pytest.raises(ValueError):
        session_window_utc(DAY, start_et=start_et, end_et=end_et)


def test_only_the_allowed_host_is_reachable() -> None:
    assert_allowed_url(httpx.URL(f"https://{ALLOWED_HOST}/v2/stocks/bars"))
    for url in (
        "http://data.alpaca.markets/v2/stocks/bars",
        "https://api.alpaca.markets/v2/stocks/bars",
        "https://data.alpaca.markets.example.com/v2/stocks/bars",
        "https://data.alpaca.markets:8443/v2/stocks/bars",
        "https://user:pw@data.alpaca.markets/v2/stocks/bars",
    ):
        with pytest.raises(FetchError):
            assert_allowed_url(httpx.URL(url))


def test_missing_credentials_name_the_variables_and_never_their_values() -> None:
    with pytest.raises(MissingCredentials) as caught:
        load_credentials({})

    message = str(caught.value)
    assert KEY_ENV in message
    assert SECRET_ENV in message


def test_blank_key_is_reported_by_name_only() -> None:
    with pytest.raises(MissingCredentials) as caught:
        load_credentials({KEY_ENV: "   ", SECRET_ENV: SECRET})

    message = str(caught.value)
    assert KEY_ENV in message
    assert SECRET_ENV not in message
    assert SECRET not in message


def test_credentials_are_read_from_the_named_variables() -> None:
    assert load_credentials({KEY_ENV: KEY, SECRET_ENV: SECRET}) == (KEY, SECRET)


def test_session_with_no_bars_returns_empty_lists_for_each_symbol() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"bars": {}, "next_page_token": None})

    result = _fetch(handler, symbols=("NVDA", "QQQ"))

    assert result == {"NVDA": [], "QQQ": []}
