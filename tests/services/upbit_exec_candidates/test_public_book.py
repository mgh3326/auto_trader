"""Public orderbook GET: one pinned URL, exact decimals, sanitized failures (hk 7356)."""

from __future__ import annotations

import json

import httpx
import pytest

from app.services.upbit_exec_candidates import public_book
from tests.services.upbit_exec_candidates._fixtures import NOW, book_row

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_batches_requests_and_keeps_numbers_as_text(monkeypatch) -> None:
    monkeypatch.setattr(public_book, "BATCH_SIZE", 2)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        markets = request.url.params["markets"].split(",")
        body = json.dumps(
            [book_row(m, bid="1.5", ask="1.50000001", size="0.1") for m in markets]
        ).replace('"0.1"', "0.1")
        return httpx.Response(200, content=body.encode())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows, errors = await public_book.fetch_orderbooks(
            ["KRW-A", "KRW-B", "KRW-C"], client=client, clock=lambda: NOW
        )
    assert seen == [
        "https://api.upbit.com/v1/orderbook?markets=KRW-A,KRW-B",
        "https://api.upbit.com/v1/orderbook?markets=KRW-C",
    ]
    assert errors == {}
    row, received = rows["KRW-C"]
    assert received == NOW
    assert row["orderbook_units"][0]["ask_size"] == "0.1"


@pytest.mark.asyncio
async def test_http_error_marks_only_that_batch(monkeypatch) -> None:
    monkeypatch.setattr(public_book, "BATCH_SIZE", 1)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["markets"] == "KRW-A":
            return httpx.Response(500, content=b"secret body")
        return httpx.Response(
            200, content=json.dumps([book_row("KRW-B", bid="1", ask="2")]).encode()
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows, errors = await public_book.fetch_orderbooks(
            ["KRW-A", "KRW-B"], client=client, clock=lambda: NOW
        )
    assert errors == {"KRW-A": "OrderbookReadError"}
    assert set(rows) == {"KRW-B"}


@pytest.mark.asyncio
async def test_redirect_is_not_followed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://example.com/"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False
    ) as client:
        rows, errors = await public_book.fetch_orderbooks(["KRW-A"], client=client)
    assert rows == {}
    assert errors == {"KRW-A": "OrderbookReadError"}


@pytest.mark.parametrize("body", [b"not json", b"{}", b"[1]"])
def test_malformed_bodies_are_refused(body: bytes) -> None:
    with pytest.raises(public_book.OrderbookReadError):
        public_book.parse_orderbook_body(body)


def test_url_allowlist() -> None:
    public_book._check_url(public_book.ORDERBOOK_URL)
    for url in (
        "http://api.upbit.com/v1/orderbook",
        "https://api.upbit.com/v1/orders",
        "https://evil.example/v1/orderbook",
        "https://user:pw@api.upbit.com/v1/orderbook",
    ):
        with pytest.raises(public_book.OrderbookReadError):
            public_book._check_url(url)
