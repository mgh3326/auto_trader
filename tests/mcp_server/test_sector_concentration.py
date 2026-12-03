import pytest

from app.mcp_server.tooling import order_validation as ov


async def _weights_ok(*, market, account_ctx):
    # semis cluster currently 800k of 10M total = 8%
    return {
        "clusters": {"semis_memory": 800_000.0},
        "total_krw": 10_000_000.0,
        "usd_krw": 1350.0,
    }


async def _cluster_semis(*, symbol, market):
    return "semis_memory"


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def __iter__(self):
        return iter(self._rows)


class _FakeSession:
    def __init__(self, snapshot_rows, close_rows, calls):
        self.snapshot_rows = snapshot_rows
        self.close_rows = close_rows
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, statement, params):
        sql = str(statement)
        self.calls.append(sql)
        return _FakeResult(
            self.snapshot_rows if "WITH snapshots AS" in sql else self.close_rows
        )


def _stored_db(monkeypatch, snapshot_rows, close_rows):
    calls = []
    monkeypatch.setattr(
        "app.core.db.AsyncSessionLocal",
        lambda: _FakeSession(snapshot_rows, close_rows, calls),
    )

    async def lookup(db, *, symbol, market):
        return _sector_label(symbol)

    monkeypatch.setattr(ov, "_lookup_symbol_sector_label", lookup)
    return calls


def _sector_label(symbol):
    return "Semiconductors"


@pytest.mark.asyncio
async def test_within_cap():
    out = await ov.evaluate_sector_concentration(
        symbol="005930",
        market="kr",
        order_estimated_value=100_000.0,
        order_currency="KRW",
        account_ctx={},
        _weights_provider=_weights_ok,
        _cluster_resolver=_cluster_semis,
    )
    assert out["verdict"] == "within"
    assert out["cluster"] == "semis_memory"
    assert out["cap_pct"] == 10
    assert out["fail_open"] is False
    # projected = (800k + 100k) / (10M + 100k) ~= 8.9%
    assert 8.5 < out["projected_pct"] < 9.3


@pytest.mark.asyncio
async def test_over_cap_warns_but_does_not_block():
    async def _weights_hot(*, market, account_ctx):
        return {
            "clusters": {"semis_memory": 950_000.0},
            "total_krw": 10_000_000.0,
            "usd_krw": 1350.0,
        }

    out = await ov.evaluate_sector_concentration(
        symbol="000660",
        market="kr",
        order_estimated_value=300_000.0,
        order_currency="KRW",
        account_ctx={},
        _weights_provider=_weights_hot,
        _cluster_resolver=_cluster_semis,
    )
    assert out["verdict"] == "over"
    assert "warning" in out
    assert out["fail_open"] is False


@pytest.mark.asyncio
async def test_crypto_fails_open():
    out = await ov.evaluate_sector_concentration(
        symbol="KRW-BTC",
        market="crypto",
        order_estimated_value=100_000.0,
        order_currency="KRW",
        account_ctx={},
        _weights_provider=_weights_ok,
        _cluster_resolver=_cluster_semis,
    )
    assert out["verdict"] == "unknown"
    assert out["fail_open"] is True
    assert "crypto" in out["reason"]


@pytest.mark.asyncio
async def test_unmapped_cluster_fails_open():
    async def _no_cluster(*, symbol, market):
        return None

    out = await ov.evaluate_sector_concentration(
        symbol="123456",
        market="kr",
        order_estimated_value=100_000.0,
        order_currency="KRW",
        account_ctx={},
        _weights_provider=_weights_ok,
        _cluster_resolver=_no_cluster,
    )
    assert out["verdict"] == "unknown"
    assert out["fail_open"] is True


@pytest.mark.asyncio
async def test_provider_exception_fails_open():
    async def _boom(*, market, account_ctx):
        raise RuntimeError("broker down")

    out = await ov.evaluate_sector_concentration(
        symbol="005930",
        market="kr",
        order_estimated_value=100_000.0,
        order_currency="KRW",
        account_ctx={},
        _weights_provider=_boom,
        _cluster_resolver=_cluster_semis,
    )
    assert out["verdict"] == "unknown"
    assert out["fail_open"] is True
    assert "broker down" in out["reason"]


@pytest.mark.asyncio
async def test_missing_order_value_uses_current_only():
    out = await ov.evaluate_sector_concentration(
        symbol="005930",
        market="kr",
        order_estimated_value=None,
        order_currency="KRW",
        account_ctx={},
        _weights_provider=_weights_ok,
        _cluster_resolver=_cluster_semis,
    )
    # current 8% within cap; projected omitted or equals current
    assert out["verdict"] == "within"
    assert out["current_pct"] == pytest.approx(8.0, abs=0.01)


# --- ROB-646 Finding 1: whole-portfolio aggregation + per-position market ---


@pytest.mark.asyncio
async def test_compute_weights_aggregates_stored_whole_portfolio(monkeypatch):
    monkeypatch.setattr(ov, "_SECTOR_WEIGHTS_CACHE", {})
    _stored_db(
        monkeypatch,
        [
            {
                "account": "kis",
                "market": "kr",
                "reasons": [],
                "holdings": [{"symbol": "005930", "quantity": "1"}],
            },
            {
                "account": "kis",
                "market": "us",
                "reasons": [],
                "holdings": [{"symbol": "AAPL", "quantity": "1"}],
                "account_fx": {"USD/KRW": {"rate": "1300"}},
                "account_reasons": [],
            },
            {
                "account": "upbit",
                "market": "crypto",
                "reasons": [],
                "holdings": [{"symbol": "KRW-BTC", "quantity": "1"}],
            },
        ],
        [
            {"symbol": "005930", "close": 800000},
            {"symbol": "AAPL", "close": 1200 / 1.3},
            {"symbol": "KRW-BTC", "close": 2000000},
        ],
    )

    async def _no_broker_prices(**kwargs):
        raise AssertionError("sector preview must not request live portfolio prices")

    monkeypatch.setattr(
        "app.mcp_server.tooling.portfolio_allocation.get_portfolio_allocation_impl",
        _no_broker_prices,
    )
    out = await ov.compute_sector_cluster_weights(
        market="kr", account_ctx={"is_mock": False}
    )
    # crypto counts toward the denominator (it IS part of the portfolio)
    assert out["total_krw"] == 4_000_000.0
    # KR + US semis holdings aggregate into one cluster
    assert out["clusters"]["semis_memory"] == 2_000_000.0
    assert out["usd_krw"] == 1300.0


@pytest.mark.asyncio
async def test_compute_weights_resolves_per_position_market(monkeypatch):
    # A US holding with no inline sector label must be looked up in the US
    # universe even though the *buy's* market is "kr" (whole-portfolio view).
    monkeypatch.setattr(ov, "_SECTOR_WEIGHTS_CACHE", {})
    _stored_db(
        monkeypatch,
        [
            {
                "account": "kis",
                "market": "us",
                "reasons": [],
                "holdings": [{"symbol": "AAPL", "quantity": "1"}],
                "account_fx": {"USD/KRW": {"rate": "1000"}},
                "account_reasons": [],
            }
        ],
        [{"symbol": "AAPL", "close": 1000}],
    )
    seen: dict[str, str] = {}

    async def _fake_lookup(db, *, symbol, market):
        seen["symbol"] = symbol
        seen["market"] = market
        return "Semiconductors"

    monkeypatch.setattr(ov, "_lookup_symbol_sector_label", _fake_lookup)

    out = await ov.compute_sector_cluster_weights(
        market="kr", account_ctx={"is_mock": False}
    )
    assert seen["market"] == "us"
    assert seen["symbol"] == "AAPL"
    assert out["clusters"]["semis_memory"] == 1_000_000.0


@pytest.mark.asyncio
async def test_30_holding_weights_use_no_broker_price_calls_and_cache(monkeypatch):
    monkeypatch.setattr(ov, "_SECTOR_WEIGHTS_CACHE", {})
    positions = [
        {
            "account": "kis",
            "market": "kr",
            "reasons": [],
            "holdings": [{"symbol": f"{i:06}", "quantity": "1"} for i in range(30)],
        }
    ]
    db_calls = _stored_db(
        monkeypatch,
        positions,
        [{"symbol": f"{i:06}", "close": 1000} for i in range(30)],
    )
    broker_price_calls = 0

    async def _counting_broker_prices(**kwargs):
        nonlocal broker_price_calls
        broker_price_calls += 1
        raise AssertionError("unexpected broker price call")

    from app.mcp_server.tooling import portfolio_holdings

    monkeypatch.setattr(
        portfolio_holdings,
        "_fetch_price_map_for_positions",
        _counting_broker_prices,
    )
    monkeypatch.setattr(
        "app.mcp_server.tooling.portfolio_allocation.get_portfolio_allocation_impl",
        _counting_broker_prices,
    )
    from unittest.mock import AsyncMock

    from app.mcp_server.tooling import order_execution

    async def evaluate_with_test_cluster(**kwargs):
        return await ov.evaluate_sector_concentration(
            **kwargs, _cluster_resolver=_cluster_semis
        )

    monkeypatch.setattr(
        order_execution,
        "evaluate_sector_concentration",
        evaluate_with_test_cluster,
    )
    monkeypatch.setattr(
        order_execution, "_fetch_current_price", AsyncMock(return_value=1000.0)
    )
    monkeypatch.setattr(
        order_execution,
        "_build_preview",
        AsyncMock(
            return_value={
                "price": 1000,
                "quantity": 1,
                "estimated_value": 1000.0,
                "fee": 0,
            }
        ),
    )
    monkeypatch.setattr(
        order_execution,
        "_check_balance_and_warn",
        AsyncMock(return_value=(None, None)),
    )
    monkeypatch.setattr(order_execution, "_record_order_history", AsyncMock())
    preview = await order_execution._place_order_impl(
        symbol="005930",
        side="buy",
        order_type="limit",
        quantity=1,
        price=1000.0,
        dry_run=True,
        is_mock=False,
    )
    assert preview["success"] is True
    assert preview["sector_concentration"]["verdict"] in {"over", "within"}
    assert broker_price_calls == 0
    reads_after_preview = len(db_calls)
    await ov.compute_sector_cluster_weights(market="kr", account_ctx={"is_mock": False})
    assert len(db_calls) == reads_after_preview


@pytest.mark.asyncio
async def test_missing_stored_snapshot_is_unknown_and_fail_open(monkeypatch):
    monkeypatch.setattr(ov, "_SECTOR_WEIGHTS_CACHE", {})
    _stored_db(monkeypatch, [], [])
    out = await ov.evaluate_sector_concentration(
        symbol="005930",
        market="kr",
        order_estimated_value=100_000.0,
        order_currency="KRW",
        account_ctx={},
        _cluster_resolver=_cluster_semis,
    )
    assert out["verdict"] == "unknown"
    assert out["fail_open"] is True
    assert "snapshot missing" in out["reason"]

    from unittest.mock import AsyncMock

    from app.mcp_server.tooling import order_execution

    async def evaluate_with_test_cluster(**kwargs):
        return await ov.evaluate_sector_concentration(
            **kwargs, _cluster_resolver=_cluster_semis
        )

    monkeypatch.setattr(
        order_execution,
        "evaluate_sector_concentration",
        evaluate_with_test_cluster,
    )
    monkeypatch.setattr(
        order_execution, "_fetch_current_price", AsyncMock(return_value=55000.0)
    )
    monkeypatch.setattr(
        order_execution,
        "_build_preview",
        AsyncMock(
            return_value={
                "price": 55000,
                "quantity": 1,
                "estimated_value": 55000.0,
                "fee": 0,
            }
        ),
    )
    monkeypatch.setattr(
        order_execution,
        "_check_balance_and_warn",
        AsyncMock(return_value=(None, None)),
    )
    monkeypatch.setattr(order_execution, "_record_order_history", AsyncMock())
    preview = await order_execution._place_order_impl(
        symbol="005930",
        side="buy",
        order_type="limit",
        quantity=1,
        price=55000.0,
        dry_run=True,
        is_mock=False,
    )
    assert preview["success"] is True
    assert preview["sector_concentration"]["verdict"] == "unknown"
