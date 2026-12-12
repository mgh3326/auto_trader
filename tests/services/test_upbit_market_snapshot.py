import json
from decimal import Decimal

import pytest

from app.services import upbit_market_snapshot as snapshot


class _Response:
    def __init__(self, payload):
        self.content = (
            payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        )

    def raise_for_status(self):
        return None


class _Client:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, url, params=None):
        if url.endswith("/market/all"):
            return _Response(
                [
                    {"market": "KRW-AAA", "korean_name": "가", "english_name": "A"},
                    {"market": "KRW-BBB", "korean_name": "나", "english_name": "B"},
                ]
            )
        return _Response(
            b'[{"market":"KRW-AAA","trade_timestamp":1796947200000,"trade_price":12.340001,"signed_change_rate":0.012345,"acc_trade_price_24h":123456789012345.6789,"acc_trade_volume_24h":2.00000001},{"market":"KRW-BBB","trade_timestamp":1796947200000,"trade_price":1,"signed_change_rate":-0.1,"acc_trade_price_24h":2,"acc_trade_volume_24h":3}]'
        )


@pytest.mark.asyncio
async def test_upbit_recorded_shape_fixture_preserves_decimal_ticker_values(
    monkeypatch,
):
    monkeypatch.setattr(snapshot.httpx, "AsyncClient", lambda **kwargs: _Client())
    rows, status = await snapshot._fetch()
    assert status == {"status": "complete", "row_count": 2, "market_count": 2}
    first = rows[0]
    assert first["market"] == "KRW-AAA"
    assert first["trade_price"] == Decimal("12.340001")
    assert first["acc_trade_price_24h"] == Decimal("123456789012345.6789")
    assert first["acc_trade_volume_24h"] == Decimal("2.00000001")
    assert first["provider_time"].tzinfo is not None
    assert first["first_received_at"].tzinfo is not None
