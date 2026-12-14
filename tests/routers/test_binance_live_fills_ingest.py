from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.services.brokers.binance.live_fills.attribution import (
    attribute,
    load_pilot_orders,
)
from app.services.brokers.binance.live_fills.collector import parse_fill

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

PATH = "/trading/api/binance-live-fills/ingest"
HEADER = "X-Binance-Fills-Ingest-Token"
FINGERPRINT = "a" * 64

FILL = {
    "account_fingerprint": FINGERPRINT,
    "product": "usdm",
    "symbol": "BTCUSDT",
    "trade_id": 123,
    "order_id": 456,
    "client_order_id": "wire-client-id",
    "side": "BUY",
    "price": "50000.0100",
    "qty": "0.0020",
    "quote_qty": "100.00002000",
    "commission": "0.040000",
    "commission_asset": "USDT",
    "is_maker": False,
    "realized_pnl": "-0.010000",
    "position_side": "BOTH",
    "trade_time": "2026-12-14T00:00:00Z",
    "received_at": "2026-12-14T09:00:01+09:00",
    "raw_sha256": "b" * 64,
}
REST_FILL = {
    "id": 123,
    "orderId": 456,
    "symbol": "BTCUSDT",
    "price": FILL["price"],
    "qty": FILL["qty"],
    "quoteQty": FILL["quote_qty"],
    "commission": FILL["commission"],
    "commissionAsset": "USDT",
    "maker": False,
    "buyer": True,
    "side": "BUY",
    "realizedPnl": FILL["realized_pnl"],
    "positionSide": "BOTH",
    "time": 1797206400000,
}


class FakeSession:
    def __init__(self):
        self.rows = {}
        self.journal = [("p4-claim", {"order_id": 456})]
        self.fail_trade_id = None
        self.conflict_trade_id = None
        self.acquires = 0
        self.commits = 0
        self.savepoints = 0
        self.rollbacks = 0

    @asynccontextmanager
    async def begin_nested(self):
        self.savepoints += 1
        before = self.rows.copy()
        try:
            yield
        except (SQLAlchemyError, ValueError):
            self.rows = before
            self.rollbacks += 1
            raise

    async def execute(self, statement, params):
        assert "review.binance_usdm_pilot_events" in str(statement)
        assert params["fingerprint"] == FINGERPRINT
        return self.journal if params["symbol"] == "BTCUSDT" else []

    async def scalar(self, statement, params):
        key = tuple(
            params[field]
            for field in ("account_fingerprint", "product", "symbol", "trade_id")
        )
        if str(statement).lstrip().startswith("SELECT EXISTS"):
            return key in self.rows
        assert (
            "ON CONFLICT (account_fingerprint, product, symbol, trade_id) DO NOTHING"
            in str(statement)
        )
        assert "RETURNING 1" in str(statement)
        if key in self.rows or params["trade_id"] == self.conflict_trade_id:
            return None
        if params["trade_id"] == self.fail_trade_id:
            raise SQLAlchemyError("synthetic write error")
        self.rows[key] = params
        return 1

    async def commit(self):
        self.commits += 1


@pytest.fixture
def db():
    return FakeSession()


@pytest_asyncio.fixture
async def client(monkeypatch, db):
    from app.main import api

    monkeypatch.setattr(settings, "BINANCE_LIVE_FILLS_INGEST_ENABLED", "true")
    monkeypatch.setattr(settings, "BINANCE_LIVE_FILLS_INGEST_TOKEN", "test-token")
    monkeypatch.setattr(
        settings, "BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT", FINGERPRINT
    )
    app = api

    async def get_fake_db():
        db.acquires += 1
        yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, get_fake_db)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as http:
        yield http


async def post(client, *fills, token="test-token", path=PATH):
    headers = {HEADER: token} if token is not None else {}
    return await client.post(
        path, json={"source_run_id": "fixture", "fills": list(fills)}, headers=headers
    )


@pytest.mark.parametrize(
    ("enabled", "expected", "supplied", "status"),
    [
        ("", "", None, 404),
        ("True", "test-token", "test-token", 404),
        ("true", "", "test-token", 403),
        ("true", "test-token", "wrong", 401),
        ("true", "test-token", None, 401),
    ],
)
async def test_auth_gates_precede_db(
    client, db, monkeypatch, enabled, expected, supplied, status
):
    monkeypatch.setattr(settings, "BINANCE_LIVE_FILLS_INGEST_ENABLED", enabled)
    monkeypatch.setattr(settings, "BINANCE_LIVE_FILLS_INGEST_TOKEN", expected)
    session_auth_calls = []

    async def active_session(_request):
        session_auth_calls.append(True)
        return object()

    monkeypatch.setattr(AuthMiddleware, "_load_user", staticmethod(active_session))
    client.cookies.set("session", "session-cookie")
    for path in (PATH, PATH + "/"):
        assert (
            await post(client, FILL, token=supplied, path=path)
        ).status_code == status
    assert session_auth_calls == []
    assert db.acquires == 0


@pytest.mark.parametrize("size", [0, 201])
async def test_envelope_batch_bounds(client, db, size):
    assert (await post(client, *([FILL] * size))).status_code == 422
    assert db.savepoints == db.commits == 0


async def test_mixed_items_use_isolated_savepoints_and_preserve_order(client, db):
    db.fail_trade_id = 125
    db.conflict_trade_id = 126
    spot = dict(FILL, product="spot", realized_pnl=None, position_side=None)
    response = await post(
        client,
        FILL,
        None,
        dict(FILL, price=50000.01),
        dict(FILL, account_fingerprint="c" * 64),
        dict(FILL, trade_id=125),
        dict(FILL, trade_id=126),
        spot,
    )
    assert response.status_code == 200
    assert response.json() == {
        "results": [
            {"status": "inserted", "reason": None},
            {"status": "rejected", "reason": "invalid_fill"},
            {"status": "rejected", "reason": "invalid_fill"},
            {"status": "rejected", "reason": "account_fingerprint_mismatch"},
            {"status": "rejected", "reason": "storage_error"},
            {"status": "unchanged", "reason": None},
            {"status": "inserted", "reason": None},
        ]
    }
    assert (db.savepoints, db.rollbacks, db.commits) == (4, 1, 1)
    assert len(db.rows) == 2
    assert db.rows[(FINGERPRINT, "spot", "BTCUSDT", 123)]["origin"] == "manual"


async def test_rest_attribution_parity_and_replay(client, db):
    received = datetime(2026, 12, 14, 0, 0, 1, tzinfo=UTC)
    pilot = await load_pilot_orders(
        lambda: asynccontextmanager_session(db), FINGERPRINT, "BTCUSDT"
    )
    expected = attribute(
        parse_fill(REST_FILL, FINGERPRINT, "usdm", "BTCUSDT", received), pilot
    )
    response = await post(client, FILL)
    assert response.json() == {"results": [{"status": "inserted", "reason": None}]}
    row = db.rows[(FINGERPRINT, "usdm", "BTCUSDT", 123)]
    assert row["origin"] == expected.origin == "p4"
    assert row["client_order_id"] == expected.client_order_id == "p4-claim"
    assert row["price"].as_tuple() == Decimal(FILL["price"]).as_tuple()
    assert row["trade_time"] == expected.trade_time
    assert row["first_received_at"] == expected.first_received_at
    db.journal = [("pending", None)]
    replay = await post(client, dict(FILL, raw_sha256="c" * 64))
    assert replay.json() == {"results": [{"status": "unchanged", "reason": None}]}
    assert row["raw_sha256"] == FILL["raw_sha256"]


@asynccontextmanager
async def asynccontextmanager_session(db):
    yield db


async def test_attribution_pending_leaves_no_row_for_later_retry(client, db):
    db.journal = [("p4-claim", None)]
    response = await post(client, FILL)
    assert response.json() == {
        "results": [{"status": "rejected", "reason": "attribution_pending"}]
    }
    assert db.rows == {}
    db.journal = [("p4-claim", {"order_id": 456})]
    retry = await post(client, FILL)
    assert retry.json() == {"results": [{"status": "inserted", "reason": None}]}


async def _fail_commit():
    raise SQLAlchemyError("synthetic commit failure")


async def test_failed_commit_event_omits_ingest_credential(client, db, monkeypatch):
    from sentry_sdk.consts import DEFAULT_OPTIONS
    from sentry_sdk.utils import event_from_exception

    from app.monitoring.sentry import _before_send

    opaque = "M5YA7Psq_K6wP.Jr2z"
    monkeypatch.setattr(settings, "BINANCE_LIVE_FILLS_INGEST_TOKEN", opaque)

    monkeypatch.setattr(db, "commit", _fail_commit)
    with pytest.raises(SQLAlchemyError, match="synthetic commit failure") as error:
        await post(client, FILL, token=opaque)

    # The in-process HTTP client shares a Python stack with the server.
    traceback = error.value.__traceback__
    while (
        traceback
        and traceback.tb_frame.f_globals.get("__name__") != "httpx._transports.asgi"
    ):
        traceback = traceback.tb_next
    assert traceback is not None and traceback.tb_next is not None
    event, hint = event_from_exception(
        (type(error.value), error.value, traceback.tb_next),
        client_options={**DEFAULT_OPTIONS, "include_local_variables": True},
    )
    sanitized = _before_send(event, hint)
    assert sanitized is not None
    assert opaque not in repr(sanitized)


async def test_ingest_test_file_has_exactly_one_ci_shard():
    from pathlib import Path

    from scripts.ci.file_shard_plan import (
        load_all_shard_manifests,
        validate_exact_cover,
    )

    test_path = "tests/routers/test_binance_live_fills_ingest.py"
    manifest_dir = Path(__file__).resolve().parents[2] / "ci_shards"
    shards = load_all_shard_manifests(manifest_dir, 4)
    expected = {path for paths in shards.values() for path in paths} | {test_path}
    validate_exact_cover(shard_files=shards, authoritative_files=expected)


async def test_noncanonical_symbol_is_rejected_and_canonical_symbol_is_attributed(
    client, db
):
    invalid = await post(client, dict(FILL, symbol="btcusdt"))
    assert invalid.json() == {
        "results": [{"status": "rejected", "reason": "invalid_fill"}]
    }
    assert db.rows == {}
    valid = await post(client, FILL)
    assert valid.json() == {"results": [{"status": "inserted", "reason": None}]}
    assert db.rows[(FINGERPRINT, "usdm", "BTCUSDT", 123)]["origin"] == "p4"


@pytest.mark.parametrize(
    ("field", "amount"), [("price", "0"), ("price", "-1"), ("qty", "0"), ("qty", "-1")]
)
async def test_nonpositive_execution_values_leave_key_available(
    client, db, field, amount
):
    invalid = await post(client, dict(FILL, **{field: amount}))
    assert invalid.json() == {
        "results": [{"status": "rejected", "reason": "invalid_fill"}]
    }
    assert db.rows == {}
    valid = await post(client, FILL)
    assert valid.json() == {"results": [{"status": "inserted", "reason": None}]}
    assert db.rows[(FINGERPRINT, "usdm", "BTCUSDT", 123)]["realized_pnl"] < 0
