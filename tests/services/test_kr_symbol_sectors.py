"""Recorded response contracts for the complete Naver KR sector reader."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.services.kr_symbol_sectors import (
    BASE_URL,
    KRSectorFetchError,
    NaverKRSectorClient,
    parse_industry_list,
    parse_industry_members,
)

pytestmark = pytest.mark.unit
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kr_symbol_sectors"


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def test_parsers_read_recorded_industry_and_member_shapes() -> None:
    total, (industry,) = parse_industry_list(fixture("industries_page.json"))
    member_total, members = parse_industry_members(fixture("members_page.json"))

    assert total == 1
    assert (industry.no, industry.name, industry.total_count) == (330, "생명보험", 2)
    assert member_total == 2
    assert members == ["032830", "085620"]
    assert parse_industry_members(fixture("members_empty_page.json")) == (2, [])
    assert parse_industry_members(
        {"totalCount": 1, "stocks": [{"itemCode": "243890", "stockEndType": "etf"}]}
    ) == (1, ["243890"])


@pytest.mark.asyncio
async def test_client_reads_list_and_members_until_empty_page() -> None:
    requested: list[tuple[str, dict[str, str]]] = []
    response_by_path = {
        "/api/stocks/industry": [
            fixture("industries_page.json"),
        ],
        "/api/stocks/industry/330": [
            fixture("members_page.json"),
            fixture("members_empty_page.json"),
        ],
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        requested.append((request.url.path, dict(request.url.params)))
        body = response_by_path[request.url.path].pop(0)
        return httpx.Response(
            200,
            headers={"content-type": "application/json;charset=UTF-8"},
            json=body,
        )

    client = NaverKRSectorClient(
        http=httpx,
        sleep=_no_sleep,
        monotonic=_constant_clock,
    )
    client._http = _MockHttp(handler)
    industries, mapping = await client.fetch_sector_map()

    assert [industry.name for industry in industries] == ["생명보험"]
    assert set(mapping) == {"032830", "085620"}
    assert all(
        (industry.no, industry.name) == (330, "생명보험")
        for industry in mapping.values()
    )
    assert [params["page"] for _, params in requested] == ["1", "1", "2"]
    assert all(params["pageSize"] == "100" for _, params in requested)


@pytest.mark.asyncio
async def test_client_fails_instead_of_returning_a_partial_industry_map() -> None:
    response_by_path = {
        "/api/stocks/industry": [
            {
                **fixture("industries_page.json"),
                "groups": [
                    {
                        **fixture("industries_page.json")["groups"][0],
                        "totalCount": 3,
                    }
                ],
            },
        ],
        "/api/stocks/industry/330": [
            {
                **fixture("members_page.json"),
                "totalCount": 3,
                "groupInfo": {"no": 330, "totalCount": 3},
            },
            {
                **fixture("members_empty_page.json"),
                "totalCount": 3,
                "groupInfo": {"no": 330, "totalCount": 3},
            },
        ],
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        body = response_by_path[request.url.path].pop(0)
        return httpx.Response(
            200, headers={"content-type": "application/json"}, json=body
        )

    client = NaverKRSectorClient(sleep=_no_sleep, monotonic=_constant_clock)
    client._http = _MockHttp(handler)
    with pytest.raises(KRSectorFetchError, match="members invalid"):
        await client.fetch_sector_map()


@pytest.mark.asyncio
async def test_client_serializes_concurrent_requests_at_half_second_intervals() -> None:
    now = 0.0
    started: list[float] = []

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    async def handler(_request: httpx.Request) -> httpx.Response:
        started.append(now)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"groups": [], "totalCount": 0},
        )

    client = NaverKRSectorClient(
        http=_MockHttp(handler), sleep=sleep, monotonic=lambda: now
    )
    await asyncio.gather(
        client._get_json(BASE_URL, {"page": "1", "pageSize": "100"}),
        client._get_json(BASE_URL, {"page": "1", "pageSize": "100"}),
    )
    assert started == [0.0, 0.5]


async def _no_sleep(_seconds: float) -> None:
    return None


def _constant_clock() -> float:
    return 1.0


class _MockHttp:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def AsyncClient(self, **_kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._handler))
