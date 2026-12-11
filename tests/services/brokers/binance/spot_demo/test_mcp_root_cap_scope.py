"""hk 8707 — the spot demo MCP surface owns its own open-root cap.

Local, database-server-free checks: the real count query runs on an in-memory
SQLite fixture (same technique as ``test_legacy_count_preserves_four_trend_rows``)
and ``reserve_root_planned`` runs against a stub session. The advisory-locked
Postgres path is covered by ``test_root_reservation.py`` in CI.
"""

from __future__ import annotations

import datetime as dt
import json
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from app.services.brokers.binance.demo.ledger.repository import (
    MCP_SPOT_TAG,
    ROOT_SCOPE_LEGACY,
    ROOT_SCOPE_MCP_SPOT,
    ROOT_SCOPE_ROUNDTRIP,
    ROUNDTRIP_TAG,
    BinanceDemoLedgerRepository,
)
from app.services.brokers.binance.spot_demo import mcp_orders

_NOW = dt.datetime(2026, 12, 11, 6, 0, tzinfo=dt.UTC)


def test_mcp_metadata_source_is_the_scope_tag() -> None:
    assert mcp_orders.METADATA_SOURCE == MCP_SPOT_TAG


class _Fixture:
    def __init__(self) -> None:
        self.conn = create_engine("sqlite://").connect()
        self.conn.exec_driver_sql(
            "CREATE TABLE binance_demo_order_ledger "
            "(parent_client_order_id TEXT, lifecycle_state TEXT, metadata JSON)"
        )

    def insert(self, state: str, source: str | None, parent: str | None = None) -> None:
        meta = {"source": source} if source is not None else None
        self.conn.exec_driver_sql(
            "INSERT INTO binance_demo_order_ledger VALUES (?, ?, ?)",
            (parent, state, json.dumps(meta) if meta is not None else None),
        )

    async def scalar(self, query):
        return self.conn.execute(query).scalar_one()


async def _counts(fx: _Fixture) -> dict[str, int]:
    repo = BinanceDemoLedgerRepository(SimpleNamespace(scalar=fx.scalar))
    return {
        scope: await repo.count_open_root_lifecycles(scope=scope)
        for scope in (ROOT_SCOPE_LEGACY, ROOT_SCOPE_ROUNDTRIP, ROOT_SCOPE_MCP_SPOT)
    }


@pytest.mark.asyncio
async def test_scopes_are_disjoint_and_trend_count_ignores_mcp_roots() -> None:
    fx = _Fixture()
    for _ in range(4):
        fx.insert("filled", "trend-tsmom-v1")
    fx.insert("reconciled", "trend-tsmom-v1")
    fx.insert("filled", ROUNDTRIP_TAG)
    assert await _counts(fx) == {"legacy": 4, "roundtrip": 1, "mcp_spot": 0}

    fx.insert("planned", MCP_SPOT_TAG)
    fx.insert("filled", MCP_SPOT_TAG)
    fx.insert("filled", MCP_SPOT_TAG, parent="bdm-parent")  # child leg: no slot
    fx.insert("reconciled", MCP_SPOT_TAG)
    fx.insert("planned", None)
    assert await _counts(fx) == {"legacy": 5, "roundtrip": 1, "mcp_spot": 2}


@pytest.mark.asyncio
async def test_roundtrip_kwarg_remains_the_roundtrip_scope() -> None:
    fx = _Fixture()
    fx.insert("planned", ROUNDTRIP_TAG)
    fx.insert("planned", MCP_SPOT_TAG)
    repo = BinanceDemoLedgerRepository(SimpleNamespace(scalar=fx.scalar))
    assert await repo.count_open_root_lifecycles(roundtrip=True) == 1
    assert await repo.count_open_root_lifecycles() == 0


@pytest.mark.asyncio
async def test_unknown_scope_is_rejected() -> None:
    repo = BinanceDemoLedgerRepository(SimpleNamespace(scalar=None))
    with pytest.raises(ValueError):
        await repo.count_open_root_lifecycles(scope="nope")


class _StubSession:
    def __init__(self, fx: _Fixture) -> None:
        self.fx = fx
        self.added: list = []

    async def execute(self, *_a, **_k):  # advisory lock
        return None

    async def scalar(self, query):
        return self.fx.conn.execute(query).scalar_one()

    @asynccontextmanager
    async def begin_nested(self):
        yield

    def add(self, row) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None


async def _reserve(fx: _Fixture, *, source: str | None, cap: int):
    session = _StubSession(fx)
    repo = BinanceDemoLedgerRepository(session)

    async def no_instrument_root(**_kw):
        return False

    repo.has_open_root_lifecycle_for_instrument = no_instrument_root  # type: ignore[method-assign]
    result = await repo.reserve_root_planned(
        instrument_id=1,
        product="spot",
        venue_host="demo-api.binance.com",
        client_order_id="bdm-test",
        side="BUY",
        order_type="LIMIT",
        qty=Decimal("1"),
        price=Decimal("2"),
        notional_usdt=Decimal("2"),
        extra_metadata={"source": source} if source else None,
        global_open_root_cap=cap,
        now=_NOW,
    )
    return result


@pytest.mark.asyncio
async def test_mcp_reservation_ignores_trend_and_roundtrip_roots() -> None:
    fx = _Fixture()
    for _ in range(4):
        fx.insert("filled", "trend-tsmom-v1")
    fx.insert("filled", ROUNDTRIP_TAG)
    result = await _reserve(fx, source=MCP_SPOT_TAG, cap=3)
    assert result.status == "reserved"


@pytest.mark.asyncio
async def test_mcp_cap_counts_only_its_own_roots() -> None:
    fx = _Fixture()
    for _ in range(4):
        fx.insert("filled", "trend-tsmom-v1")
    for _ in range(3):
        fx.insert("filled", MCP_SPOT_TAG)
    refused = await _reserve(fx, source=MCP_SPOT_TAG, cap=3)
    assert refused.status == "exposure_slot_taken"
    assert refused.reason == "global_open_root_cap"
    fx.insert("reconciled", MCP_SPOT_TAG)  # closed roots free nothing extra
    assert (await _reserve(fx, source=MCP_SPOT_TAG, cap=3)).status == (
        "exposure_slot_taken"
    )


@pytest.mark.asyncio
async def test_mcp_roots_do_not_count_against_the_legacy_cap() -> None:
    fx = _Fixture()
    for _ in range(3):
        fx.insert("filled", MCP_SPOT_TAG)
    # Legacy (untagged) reservation with cap 1 and no legacy roots: admitted.
    assert (await _reserve(fx, source=None, cap=1)).status == "reserved"
    fx.insert("filled", "trend-tsmom-v1")
    assert (await _reserve(fx, source=None, cap=1)).status == "exposure_slot_taken"
