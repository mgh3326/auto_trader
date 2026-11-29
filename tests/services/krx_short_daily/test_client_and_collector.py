"""Client allowlist, session and pacing, and session-level collector contract (hk 7302).

No socket opens: the HTTP layer is a fake that records each call.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest

from app.services.krx_short_daily import collector as collector_module
from app.services.krx_short_daily.client import KrxShortClient, assert_allowed_url
from app.services.krx_short_daily.collector import collect_short_daily
from app.services.krx_short_daily.errors import (
    KrxShortHostRefusedError,
    KrxShortMalformedError,
    KrxShortTransportError,
)
from app.services.krx_short_daily.spec import DATA_URL, REFERER_URL

pytestmark = pytest.mark.unit

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "krx_short_daily"
SESSION = date(2026, 11, 25)


def _kospi() -> dict:
    return json.loads(
        (FIXTURE_DIR / "synthetic_kospi.json").read_text(encoding="utf-8")
    )


def _kosdaq() -> dict:
    """Same shape with different synthetic codes, so the two markets do not overlap."""
    payload = copy.deepcopy(_kospi())
    for row in payload["OutBlock_1"]:
        row["ISU_CD"] = "91" + row["ISU_CD"][2:]
    return payload


class FakeResponse:
    def __init__(
        self, status_code: int = 200, body: Any = None, *, not_json: bool = False
    ):
        self.status_code = status_code
        self._body = body
        self._not_json = not_json

    def json(self) -> Any:
        if self._not_json:
            raise ValueError("not json")
        return self._body


class FakeAsyncClient:
    def __init__(self, http: FakeHttp) -> None:
        self._http = http

    async def __aenter__(self) -> FakeAsyncClient:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        self._http.exited = True
        return False

    async def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._http.next_response("GET", url, kwargs)

    async def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._http.next_response("POST", url, kwargs)


class FakeHttp:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.options: list[dict[str, Any]] = []
        self.exited = False

    def AsyncClient(self, **options: Any) -> FakeAsyncClient:  # noqa: N802 - httpx API
        self.options.append(options)
        return FakeAsyncClient(self)

    def next_response(
        self, method: str, url: str, kwargs: dict[str, Any]
    ) -> FakeResponse:
        self.calls.append((method, url, kwargs))
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.mark.parametrize(
    "url",
    [
        "http://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd",
        "https://data.krx.co.kr:8443/comm/bldAttendant/getJsonData.cmd",
        "https://user@data.krx.co.kr/comm/bldAttendant/getJsonData.cmd",
        "https://data-dbg.krx.co.kr/svc/apis/sto/stk_bydd_trd",
        "https://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd?x=1",
        "https://evil.example/comm/bldAttendant/getJsonData.cmd",
    ],
)
def test_any_other_url_is_refused_before_a_socket_opens(url: str) -> None:
    with pytest.raises(KrxShortHostRefusedError):
        assert_allowed_url(url)


def test_the_two_screen_urls_pass_the_allowlist() -> None:
    assert_allowed_url(REFERER_URL)
    assert_allowed_url(DATA_URL)


@pytest.mark.asyncio
async def test_a_run_gets_the_referer_once_then_posts_without_redirects() -> None:
    http = FakeHttp([FakeResponse(200, {}), FakeResponse(200, _kospi())])
    async with KrxShortClient(http=http) as client:
        body = await client.fetch_day("kospi", SESSION)

    assert body["CURRENT_DATETIME"] == "2026.11.26 PM 11:08:16"
    assert [(method, url) for method, url, _ in http.calls] == [
        ("GET", REFERER_URL),
        ("POST", DATA_URL),
    ]
    assert all(opt["follow_redirects"] is False for opt in http.options)
    post_kwargs = http.calls[1][2]
    assert "data" not in post_kwargs
    form = parse_qsl(post_kwargs["content"])
    assert ("mktId", "STK") in form
    assert ("trdDd", "20261125") in form
    assert http.calls[1][2]["headers"] == {
        "Referer": REFERER_URL,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    }
    assert http.exited is True


@pytest.mark.asyncio
async def test_a_second_market_in_the_same_run_reuses_the_session() -> None:
    http = FakeHttp(
        [
            FakeResponse(200, {}),
            FakeResponse(200, _kospi()),
            FakeResponse(200, _kosdaq()),
        ]
    )
    async with KrxShortClient(http=http) as client:
        await client.fetch_day("kospi", SESSION)
        await client.fetch_day("kosdaq", SESSION)

    methods = [method for method, _, _ in http.calls]
    assert methods == ["GET", "POST", "POST"]  # the referer GET is not repeated
    assert ("mktId", "KSQ") in parse_qsl(http.calls[2][2]["content"])


@pytest.mark.asyncio
async def test_pacing_is_awaited_before_the_referer_and_before_every_post() -> None:
    paced: list[str] = []

    async def pace() -> None:
        paced.append("tick")

    http = FakeHttp([FakeResponse(200, {}), FakeResponse(200, _kospi())])
    async with KrxShortClient(http=http, pace=pace) as client:
        await client.fetch_day("kospi", SESSION)

    assert len(paced) == len(http.calls) == 2  # one before the GET, one before the POST


@pytest.mark.asyncio
async def test_a_failed_referer_is_retried_by_the_next_fetch() -> None:
    http = FakeHttp(
        [FakeResponse(500, {}), FakeResponse(200, {}), FakeResponse(200, _kospi())]
    )
    async with KrxShortClient(http=http) as client:
        with pytest.raises(KrxShortTransportError):
            await client.fetch_day("kospi", SESSION)
        await client.fetch_day("kospi", SESSION)

    assert [method for method, _, _ in http.calls] == ["GET", "GET", "POST"]


@pytest.mark.asyncio
async def test_a_redirect_is_refused_not_followed() -> None:
    http = FakeHttp([FakeResponse(302, {})])
    async with KrxShortClient(http=http) as client:
        with pytest.raises(KrxShortTransportError) as caught:
            await client.fetch_day("kospi", SESSION)
    assert caught.value.detail == "redirect_refused"
    assert len(http.calls) == 1


@pytest.mark.asyncio
async def test_a_non_200_post_is_a_closed_transport_error() -> None:
    http = FakeHttp([FakeResponse(200, {}), FakeResponse(500, {})])
    async with KrxShortClient(http=http) as client:
        with pytest.raises(KrxShortTransportError) as caught:
            await client.fetch_day("kospi", SESSION)
    assert caught.value.detail == "http_500"


@pytest.mark.asyncio
async def test_a_transport_exception_carries_only_the_class_name() -> None:
    http = FakeHttp([FakeResponse(200, {}), httpx.ConnectError("secret url text")])
    async with KrxShortClient(http=http) as client:
        with pytest.raises(KrxShortTransportError) as caught:
            await client.fetch_day("kospi", SESSION)
    assert str(caught.value) == "transport:ConnectError"
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


@pytest.mark.asyncio
async def test_non_object_and_non_json_bodies_are_malformed() -> None:
    http = FakeHttp([FakeResponse(200, {}), FakeResponse(200, [1, 2])])
    async with KrxShortClient(http=http) as client:
        with pytest.raises(KrxShortMalformedError) as caught:
            await client.fetch_day("kospi", SESSION)
    assert caught.value.detail == "not_object"

    http = FakeHttp([FakeResponse(200, {}), FakeResponse(200, None, not_json=True)])
    async with KrxShortClient(http=http) as client:
        with pytest.raises(KrxShortMalformedError) as caught:
            await client.fetch_day("kospi", SESSION)
    assert caught.value.detail == "json"


@pytest.mark.asyncio
async def test_fetch_outside_a_context_is_a_programming_error() -> None:
    with pytest.raises(RuntimeError):
        await KrxShortClient(http=FakeHttp([])).fetch_day("kospi", SESSION)


class StubClient:
    def __init__(self, outcomes: dict[str, Any]) -> None:
        self._outcomes = outcomes
        self.calls: list[str] = []

    async def fetch_day(self, market: str, session_date: date) -> Any:
        self.calls.append(market)
        outcome = self._outcomes[market]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def insert_spy(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_insert(
        session: object, *, rows: list, first_received_at: datetime
    ) -> int:
        calls.append({"rows": rows, "first_received_at": first_received_at})
        return len(rows)

    monkeypatch.setattr(collector_module, "insert_short_daily", fake_insert)
    return calls


@pytest.mark.asyncio
async def test_dry_run_fetches_and_writes_nothing(insert_spy: list) -> None:
    client = StubClient({"kospi": _kospi(), "kosdaq": _kosdaq()})

    result = await collect_short_daily(
        session_date=SESSION, client=client, session=None
    )

    assert result["status"] == "ok"
    assert result["exit_code"] == 0
    assert result["dry_run"] is True
    assert result["inserted"] is None
    assert result["overlap_symbols"] == 0
    assert insert_spy == []


@pytest.mark.asyncio
async def test_one_failed_market_leaves_the_whole_session_unwritten(
    insert_spy: list,
) -> None:
    client = StubClient(
        {"kospi": _kospi(), "kosdaq": KrxShortTransportError("http_500")}
    )

    result = await collect_short_daily(
        session_date=SESSION, client=client, session=object()
    )

    assert result["status"] == "failed"
    assert result["exit_code"] == 1
    assert result["markets"]["kosdaq"] == {
        "status": "failed",
        "error_code": "transport",
    }
    assert insert_spy == []


@pytest.mark.asyncio
async def test_an_empty_market_is_no_rows_and_writes_nothing(insert_spy: list) -> None:
    empty = json.loads(
        (FIXTURE_DIR / "synthetic_empty.json").read_text(encoding="utf-8")
    )
    client = StubClient({"kospi": _kospi(), "kosdaq": empty})

    result = await collect_short_daily(
        session_date=SESSION, client=client, session=object()
    )

    assert result["status"] == "no_rows"
    assert result["exit_code"] == 4
    assert result["markets"]["kosdaq"] == {"status": "no_rows"}
    assert insert_spy == []


@pytest.mark.asyncio
async def test_a_symbol_in_both_markets_fails_the_session_and_writes_nothing(
    insert_spy: list,
) -> None:
    # What a screen that ignores the KOSDAQ market id returns: the KOSPI list again.
    client = StubClient({"kospi": _kospi(), "kosdaq": _kospi()})

    result = await collect_short_daily(
        session_date=SESSION, client=client, session=object()
    )

    assert result["status"] == "failed"
    assert result["exit_code"] == 1
    assert result["error_code"] == "cross_market_duplicate"
    assert result["overlap_symbols"] > 0
    assert insert_spy == []


@pytest.mark.asyncio
async def test_a_commit_stamps_our_receipt_time_and_reports_inserted(
    insert_spy: list,
) -> None:
    received = datetime(2026, 11, 26, 14, 0, tzinfo=UTC)
    client = StubClient({"kospi": _kospi(), "kosdaq": _kosdaq()})

    result = await collect_short_daily(
        session_date=SESSION,
        client=client,
        session=object(),
        clock=lambda: received,
    )

    assert result["status"] == "ok"
    assert result["dry_run"] is False
    assert result["inserted"] == result["rows"]
    assert insert_spy[0]["first_received_at"] == received
    assert all(row["session_date"] == SESSION for row in insert_spy[0]["rows"])
    assert {row["market"] for row in insert_spy[0]["rows"]} == {"kospi", "kosdaq"}


@pytest.mark.asyncio
async def test_each_market_reports_a_stable_sha256_of_its_exact_response(
    insert_spy: list,
) -> None:
    client = StubClient({"kospi": _kospi(), "kosdaq": _kosdaq()})
    first = await collect_short_daily(session_date=SESSION, client=client)
    second = await collect_short_daily(session_date=SESSION, client=client)

    digest = first["markets"]["kospi"]["payload_sha256"]
    assert len(digest) == 64 and set(digest) <= set("0123456789abcdef")
    assert digest == second["markets"]["kospi"]["payload_sha256"]
    assert insert_spy == []
