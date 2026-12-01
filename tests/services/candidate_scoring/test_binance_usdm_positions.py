"""hk 7850: USD-M position snapshot for candidate scoring futures_close."""

import ast
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.brokers.binance.usdm_position_snapshot import (
    UsdmPositionsError,
    select_positions,
)
from app.services.candidate_scoring import inputs
from app.services.candidate_scoring.ranking import Candidate
from app.services.candidate_scoring.runs import build_payload

CUTOFF = datetime(2026, 11, 30, tzinfo=UTC)
KNOWN = CUTOFF - timedelta(hours=1)
ACCOUNT = "binance-usdm:binance_usdm:" + "c" * 64

PRICE_FACTORS = ("momentum", "distance_to_support", "rsi", "volatility", "turnover")


def priced(value: int) -> dict:
    from app.services.candidate_scoring.ranking import Observation

    return {
        name: Observation(Decimal(value), KNOWN, KNOWN, "fixture")
        for name in PRICE_FACTORS
    }


def holding_row(holdings, reasons, observed=KNOWN):
    return {
        "account": ACCOUNT,
        "market": "binance",
        "observed_at": observed,
        "reasons": reasons,
        "holdings": holdings,
    }


def test_select_positions_keeps_only_nonzero_one_way():
    rows = [
        {"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": "0.5"},
        {"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmt": "-1.25"},
        {"symbol": "SOLUSDT", "positionSide": "BOTH", "positionAmt": "0"},
        {"symbol": "XRPUSDT", "positionSide": "BOTH", "positionAmt": "0.000"},
    ]
    positions = select_positions(rows)
    assert [(p.symbol, p.side, p.size) for p in positions] == [
        ("BTCUSDT", "long", Decimal("0.5")),
        ("ETHUSDT", "short", Decimal("1.25")),
    ]


@pytest.mark.parametrize(
    "rows",
    [
        "not-a-list",
        [{"symbol": "", "positionSide": "BOTH", "positionAmt": "1"}],
        [{"symbol": "BTCUSDT", "positionSide": "LONG", "positionAmt": "1"}],
        [{"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": "x"}],
        [
            {"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": "1"},
            {"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": "2"},
        ],
        [{"positionSide": "BOTH", "positionAmt": "1"}],
    ],
)
def test_select_positions_never_infers_from_partial(rows):
    with pytest.raises(UsdmPositionsError):
        select_positions(rows)


def test_active_positions_empty_is_confirmed_empty():
    boards = {board: set() for board in inputs.BOARDS}
    coverage = inputs._active_positions([holding_row([], [])], boards)
    assert coverage["positions"] == "confirmed_empty"
    assert boards["futures_close"] == set()


def test_active_positions_partial_read_is_unavailable():
    boards = {board: set() for board in inputs.BOARDS}
    coverage = inputs._active_positions(
        [holding_row([], ["holdings_read_failed"])], boards
    )
    assert coverage["positions"] == "snapshot_unavailable"
    assert boards["futures_close"] == set()


def test_active_positions_expose_symbol_side_size():
    boards = {board: set() for board in inputs.BOARDS}
    coverage = inputs._active_positions(
        [
            holding_row(
                [
                    {"symbol": "BTCUSDT", "quantity": "0.5", "currency": "USDT"},
                    {"symbol": "ETHUSDT", "quantity": "0", "currency": "USDT"},
                ],
                [],
            )
        ],
        boards,
    )
    assert coverage["positions"] == "snapshot_available"
    assert boards["futures_close"] == {"BTCUSDT"}


def _binance_payload(universe, coverage):
    from app.services.candidate_scoring.policy import load_policy

    return build_payload(universe, CUTOFF, "binance", load_policy(), coverage)


def test_empty_confirmed_positions_report_no_positions():
    universe = {board: [] for board in inputs.BOARDS}
    coverage = {
        "positions": "confirmed_empty",
        "positions_oldest_observed_at": KNOWN.isoformat(),
    }
    payload = _binance_payload(universe, coverage)
    assert payload["board_states"]["futures_close"] == {
        "state": "empty",
        "reason": "no_positions",
    }
    assert payload["futures_close"] == []


def test_stale_empty_snapshot_does_not_report_no_positions():
    universe = {board: [] for board in inputs.BOARDS}
    coverage = {
        "positions": "confirmed_empty",
        "positions_oldest_observed_at": (CUTOFF - timedelta(days=30)).isoformat(),
    }
    payload = _binance_payload(universe, coverage)
    state = payload["board_states"]["futures_close"]
    assert state["state"] == "held"
    assert state["reason"] == "position_snapshot_stale"


def test_missing_snapshot_is_unavailable():
    universe = {board: [] for board in inputs.BOARDS}
    payload = _binance_payload(universe, {"positions": "snapshot_unavailable"})
    assert payload["board_states"]["futures_close"] == {
        "state": "unavailable",
        "reason": "position_snapshot_unavailable",
    }


def test_confirmed_positions_rank_futures_close_rows():
    universe = {board: [] for board in inputs.BOARDS}
    universe["futures_close"] = [
        Candidate("BTCUSDT", priced(3)),
        Candidate("ETHUSDT", priced(1)),
    ]
    coverage = {
        "positions": "snapshot_available",
        "positions_oldest_observed_at": KNOWN.isoformat(),
    }
    payload = _binance_payload(universe, coverage)
    assert payload["board_states"]["futures_close"]["state"] == "ranked"
    assert {row["symbol"] for row in payload["futures_close"]} == {
        "BTCUSDT",
        "ETHUSDT",
    }
    # The ranked rows must report the positions snapshot as their source,
    # never the spot-holdings feed.
    for row in payload["futures_close"]:
        assert row["holdings_snapshot_state"] == "snapshot_available"
        assert row["holdings_oldest_observed_at"] == KNOWN.isoformat()
        assert row["holdings_snapshot_stale"] is False


@pytest.mark.asyncio
async def test_capture_stores_side_and_failure_is_read_failed(monkeypatch):
    from app.services.candidate_scoring import holdings_capture

    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(scalar_one=lambda: 7)

    class FakeClient:
        def __init__(self, positions):
            self._positions = positions

        async def aclose(self):
            return None

    expected = "d" * 64
    monkeypatch.setattr(
        holdings_capture,
        "client_from_env",
        lambda: (FakeClient(None), expected),
    )

    async def fake_load(client, fingerprint):
        assert fingerprint == expected
        from app.services.brokers.binance.usdm_position_snapshot import UsdmPosition

        return [UsdmPosition("BTCUSDT", "long", Decimal("0.5"))]

    monkeypatch.setattr(holdings_capture, "load_confirmed", fake_load)
    summary = await holdings_capture.capture_holdings(
        session, "binance-usdm", "binance", commit=True
    )
    assert summary["position_count"] == 1
    stored = session.execute.await_args_list[0].args[1]
    assert stored["broker"] == "binance-usdm"
    assert stored["market"] == "binance"
    assert stored["account"] == f"binance-usdm:binance_usdm:{expected}"
    assert stored["holdings"][0]["side"] == "long"

    async def failing_load(client, fingerprint):
        raise UsdmPositionsError("positions_invalid")

    monkeypatch.setattr(holdings_capture, "load_confirmed", failing_load)
    session2 = AsyncMock()
    session2.execute.return_value = SimpleNamespace(scalar_one=lambda: 8)
    with pytest.raises(UsdmPositionsError):
        await holdings_capture.capture_holdings(
            session2, "binance-usdm", "binance", commit=True
        )
    failed = session2.execute.await_args_list[0].args[1]
    assert failed["holdings"] == []
    assert failed["reasons"] == ["holdings_read_failed"]


def test_cli_accepts_binance_usdm_scoring_flags():
    import scripts.account_value_snapshot as snapshot_cli

    args = snapshot_cli.parser().parse_args(
        ["--account", "binance-usdm", "--scoring-market", "binance"]
    )
    assert args.account == "binance-usdm"
    assert args.scoring_market == "binance"


@pytest.mark.asyncio
async def test_binance_usdm_alias_requires_scoring_mode():
    import scripts.account_value_snapshot as snapshot_cli

    args = snapshot_cli.parser().parse_args(["--account", "binance-usdm"])
    with pytest.raises(snapshot_cli.AccountInputError, match="scoring-market"):
        await snapshot_cli.run(args)


def test_position_reader_reaches_only_position_and_account_endpoints():
    root = Path(__file__).resolve().parents[3]
    path = root / "app/services/brokers/binance/usdm_position_snapshot.py"
    tree = ast.parse(path.read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
    assert "app.services.brokers.binance.usdm_live_pilot.readiness" in imported
    # The reader lives in the one Binance package (ROB-285); the only broker
    # import it may carry is the P4 readiness transport it delegates to.
    for name in imported:
        assert name == ("app.services.brokers.binance.usdm_live_pilot.readiness") or (
            not name.startswith("app.services.brokers.binance")
            and "order" not in name
            and "ledger" not in name
            and "approval" not in name
        ), name
    literals: set[str] = set()

    class Strings(ast.NodeVisitor):
        def visit_Constant(self, node: ast.Constant) -> None:
            if isinstance(node.value, str):
                literals.add(node.value)

    Strings().visit(tree)
    fapi = {s for s in literals if s.startswith("/fapi/")}
    assert fapi <= {"/fapi/v3/positionRisk", "/fapi/v3/balance"}
    blob = path.read_text()
    assert "BALANCE_PATH" in blob and "POSITION_RISK_PATH" in blob
    for forbidden in (
        "submit_order",
        "cancel_order",
        "set_leverage",
        "set_margin",
        "listenKey",
        "leverage",
        "marginType",
        "openOrders",
        "openAlgo",
        "income",
        "klines",
        "bookTicker",
        "exchangeInfo",
        "/fapi/v1/order",
    ):
        assert forbidden not in blob
