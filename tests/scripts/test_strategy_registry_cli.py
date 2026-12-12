"""Contract for scripts/strategy_registry.py (hk 8223).

Dry-run never opens a database. Commits go through append_strategy_event on the
non-live path. Stage live is never produced. Refusals print what was not written.
"""

import asyncio
import hashlib
import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.brokers.binance.trend.constants import LOCKED_LIMITS
from app.services.strategy_registry import DEFAULT_SYMBOL_BUDGET_KRW, StrategyEvent
from scripts import strategy_registry as cli

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
TREND_CONSTANTS = ROOT / "app/services/brokers/binance/trend/constants.py"
LEVEL_RULES = ROOT / "app/services/level_plans/rules.py"
TV_EVIDENCE = "evidence/2026-12-03/tv-backtest-trend-tsmom-v1"
SHA = "a" * 40


def blob_sha(path: Path) -> str:
    """git's blob object id for a file, computed without invoking git."""
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def base(
    command: str, *, strategy: str = "TREND-TSMOM-v1", markets=("binance",)
) -> list:
    out = [command, "--strategy-id", strategy, "--code-sha", SHA]
    for market in markets:
        out += ["--market", market]
    return out


def backtest_argv(metrics: dict, **kwargs) -> list:
    return base("record-backtest", **kwargs) + [
        "--evidence",
        TV_EVIDENCE,
        "--metrics",
        json.dumps(metrics),
    ]


def mock_argv(metrics: dict) -> list:
    return base("record-mock") + [
        "--evidence",
        "evidence/2026-12-03/mock-trend-tsmom-v1",
        "--metrics",
        json.dumps(metrics),
    ]


QUALIFYING = {
    "trades": 447,
    "profit_factor": "1.40",
    "net_after_costs": "272.9",
    "groups_passed": 2,
    "groups_total": 2,
    "source": "tradingview",
}


def boom(*args, **kwargs):
    raise AssertionError("dry-run must not create a database engine")


@pytest.fixture
def no_database(monkeypatch):
    monkeypatch.setattr(cli, "create_async_engine", boom)


class FakeEngine:
    def __init__(self):
        self.disposed = False

    async def dispose(self):
        self.disposed = True


class FakeBegin:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, engine):
        self.engine = engine

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def begin(self):
        return FakeBegin()


def test_dry_run_backtest_plans_without_connecting(no_database):
    args = cli.parser().parse_args(backtest_argv(QUALIFYING))
    result = asyncio.run(cli.run(args))
    assert result["persisted"] is False
    assert result["event"]["stage"] == "backtest_passed"
    assert result["event"]["metrics"]["evidence_source"] == "tradingview"


def test_commit_appends_through_the_non_live_path(monkeypatch):
    engine = FakeEngine()
    engine_kwargs: dict = {}
    calls: list = []

    def make_engine(url, **kwargs):
        engine_kwargs.update(kwargs)
        engine_kwargs["url"] = str(url)
        return engine

    async def append(db, event, **kwargs):
        calls.append((event, kwargs))
        return 7

    monkeypatch.setenv("DATABASE_URL", "postgresql://at_app@localhost/test")
    monkeypatch.setattr(cli, "create_async_engine", make_engine)
    monkeypatch.setattr(cli, "AsyncSession", FakeSession)
    monkeypatch.setattr(cli, "append_strategy_event", append)

    args = cli.parser().parse_args(backtest_argv(QUALIFYING) + ["--commit"])
    result = asyncio.run(cli.run(args))

    assert result["persisted"] is True and result["version"] == 7
    assert engine_kwargs["isolation_level"] == "READ COMMITTED"
    assert engine_kwargs["url"].startswith("postgresql+asyncpg://")
    ((event, kwargs),) = calls
    assert kwargs == {}  # default operator_write=False: the at_app function path
    assert event.stage == "backtest_passed"
    assert engine.disposed is True


def test_failed_backtest_is_refused_and_prints_its_metrics(
    no_database, monkeypatch, capsys
):
    failing = {**QUALIFYING, "profit_factor": "1.10"}
    monkeypatch.setattr(sys, "argv", ["strategy_registry", *backtest_argv(failing)])
    code = cli.main()
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["persisted"] is False
    assert payload["metrics"]["profit_factor_after_cost"] == "1.10"
    assert "persisted=false" not in payload["refused"]
    assert "기록하지 않습니다" in payload["refused"]


def test_register_dry_run_plans_and_commit_writes_nothing(
    no_database, monkeypatch, capsys
):
    argv = base("register") + ["--budget", "240", "--budget-currency", "USDT"]
    plan = asyncio.run(cli.run(cli.parser().parse_args(argv)))
    assert plan["persisted"] is False
    assert plan["plan"]["budget"] == "240"

    monkeypatch.setattr(sys, "argv", ["strategy_registry", *argv, "--commit"])
    code = cli.main()
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["persisted"] is False
    assert "아무 행도 쓰지 않습니다" in payload["refused"]
    assert payload["plan"]["strategy_id"] == "TREND-TSMOM-v1"


def test_stage_live_is_not_expressible_and_is_refused_structurally():
    with pytest.raises(SystemExit):
        cli.parser().parse_args(backtest_argv(QUALIFYING) + ["--stage", "live"])
    with pytest.raises(SystemExit):
        cli.parser().parse_args(
            mock_argv({"round_trips": 1, "net_after_costs": "1"}) + ["--stage", "live"]
        )
    live = StrategyEvent(
        strategy_id="TREND-TSMOM-v1",
        code_sha=SHA,
        markets=["binance"],
        price_inputs=[],
        non_price_inputs=[],
        stage="live",
        evidence_refs=[TV_EVIDENCE],
        metrics={},
        live_decision_ref="decision/2026-12-03/at-live-orders-by-approved-strategy",
    )
    with pytest.raises(ValueError, match="stage live"):
        cli.refuse_live(live)


@pytest.mark.parametrize(
    ("metrics_patch", "message"),
    [
        ({"extra": 1}, "unknown metrics keys"),
        ({"source": "vendor"}, "source must be one of"),
        ({"profit_factor": 1.4}, "decimal string"),
        ({"profit_factor": "NaN"}, "finite"),
        ({"profit_factor": "abc"}, "decimal string"),
        ({"profit_factor": "-1.0"}, "."),
        ({"net_after_costs": "Infinity"}, "finite"),
        ({"trades": -1}, "non-negative integer"),
        ({"trades": True}, "non-negative integer"),
        ({"groups_passed": 3}, "groups_passed"),
        ({"groups_total": 0}, "groups_passed"),
        ({"budget": {"currency": "EUR", "amount": "1"}}, "."),
        ({"budget": {"currency": "USDT"}}, "budget must be an object"),
        ({"budget": {"currency": "USDT", "amount": "0"}}, "."),
    ],
)
def test_backtest_metrics_validation(metrics_patch, message):
    metrics = {**QUALIFYING, **metrics_patch}
    args = cli.parser().parse_args(backtest_argv(metrics))
    with pytest.raises(ValueError, match=message):
        cli.backtest_event(args)


def test_missing_metric_key_is_refused():
    metrics = dict(QUALIFYING)
    del metrics["source"]
    with pytest.raises(ValueError, match="missing metrics keys"):
        cli.backtest_event(cli.parser().parse_args(backtest_argv(metrics)))


@pytest.mark.parametrize("raw", ["[]", "NaN", '{"trades": Infinity}'])
def test_metrics_must_be_a_plain_json_object(raw):
    argv = base("record-backtest") + ["--evidence", TV_EVIDENCE, "--metrics", raw]
    with pytest.raises(ValueError):
        cli.backtest_event(cli.parser().parse_args(argv))


@pytest.mark.parametrize("key", ["no-slash-key", "evidence/has space"])
def test_evidence_must_be_an_hk_document_key(key):
    with pytest.raises(ValueError, match="hk document key"):
        cli.evidence_key(key)


def test_budget_object_is_stored_in_metrics_and_triggers_ignore_it():
    metrics = {**QUALIFYING, "budget": {"currency": "USDT", "amount": "240"}}
    event = cli.backtest_event(cli.parser().parse_args(backtest_argv(metrics)))
    dumped = event.model_dump(mode="json")["metrics"]
    assert dumped["budget"] == {"currency": "USDT", "amount": "240"}
    assert dumped["net_after_costs"] == "272.9"
    assert dumped["evidence_source"] == "tradingview"


def test_mock_expectancy_is_net_over_round_trips():
    argv = mock_argv({"round_trips": 3, "net_after_costs": "300"})
    event = cli.mock_event(cli.parser().parse_args(argv))
    assert event.stage == "mock_running"
    assert event.metrics.trades == 3
    assert event.metrics.mock_round_trip_succeeded is True
    assert event.metrics.expectancy_after_cost == Decimal("100")


def test_mock_requires_at_least_one_round_trip():
    with pytest.raises(ValueError, match="at least 1"):
        cli.mock_event(
            cli.parser().parse_args(
                mock_argv({"round_trips": 0, "net_after_costs": "1"})
            )
        )


def test_register_plan_rejects_duplicate_markets_and_over_budget_krw():
    with pytest.raises(ValueError):
        cli.register_plan(
            cli.parser().parse_args(
                base("register", markets=("kr", "kr")) + ["--budget", "100"]
            )
        )
    with pytest.raises(ValueError, match="exceeds"):
        cli.register_plan(
            cli.parser().parse_args(
                base("register", markets=("kr",)) + ["--budget", "3000001"]
            )
        )


def test_register_plan_rejects_malformed_code_sha():
    argv = [
        "register",
        "--strategy-id",
        "X",
        "--code-sha",
        "not-a-sha",
        "--market",
        "kr",
        "--budget",
        "1",
    ]
    with pytest.raises(ValueError):
        cli.register_plan(cli.parser().parse_args(argv))


# --- Fixtures pinned to the repository (no DB writes; these are test data only) ---


TREND_CODE_SHA = (
    "0a7dac2d4dccfb750ad16b7e25cddce600842f94"  # git blob of trend/constants.py
)
LEVEL_CODE_SHA = (
    "b2d563a59f64fb4f7d132dc007dd9cbf6acb0c57"  # git blob of level_plans/rules.py
)


def test_trend_tsmom_v1_fixture_matches_the_sealed_constants():
    """Drift guard: the registered code SHA is the git blob id of constants.py."""
    assert blob_sha(TREND_CONSTANTS) == TREND_CODE_SHA


def test_level_plan_v1_fixture_matches_its_rules_module():
    assert blob_sha(LEVEL_RULES) == LEVEL_CODE_SHA


def test_trend_tsmom_v1_fixture_registers_with_locked_budget_and_backtest():
    plan = cli.register_plan(
        cli.parser().parse_args(
            [
                "register",
                "--strategy-id",
                "TREND-TSMOM-v1",
                "--code-sha",
                TREND_CODE_SHA,
                "--market",
                "binance",
                "--price-input",
                "binance_usdm_4h_close",
                "--budget",
                str(LOCKED_LIMITS.max_gross_notional_usdt),
                "--budget-currency",
                "USDT",
            ]
        )
    )
    assert plan.budget == Decimal("240")
    # Evidence: TradingView Deep Backtesting of the Pine mirror, two groups (BTC, ETH).
    # PF is the lower group PF (conservative); trades are summed; net is the sum.
    metrics = {
        "trades": 447,
        "profit_factor": "1.40",
        "net_after_costs": "272.9",
        "groups_passed": 2,
        "groups_total": 2,
        "source": "tradingview",
    }
    event = cli.backtest_event(
        cli.parser().parse_args(
            backtest_argv(metrics, strategy="TREND-TSMOM-v1", markets=("binance",))
        )
    )
    assert event.stage == "backtest_passed"


def test_level_plan_v1_fixture_registration_plan():
    plan = cli.register_plan(
        cli.parser().parse_args(
            [
                "register",
                "--strategy-id",
                "level-plan-v1",
                "--code-sha",
                LEVEL_CODE_SHA,
                "--market",
                "kr",
                "--market",
                "upbit",
                "--market",
                "binance",
                "--market",
                "us_day",
                "--price-input",
                "daily_ohlc_atr14_swing_levels",
                "--non-price-input",
                "investor_flow_5d",
                "--non-price-input",
                "disclosures_10d",
                "--budget",
                str(DEFAULT_SYMBOL_BUDGET_KRW),
                "--budget-currency",
                "KRW",
            ]
        )
    )
    assert plan.markets == ["kr", "upbit", "binance", "us_day"]
    assert plan.budget == DEFAULT_SYMBOL_BUDGET_KRW
