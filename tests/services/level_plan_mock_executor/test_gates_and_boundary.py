"""Gates, dry-run and import boundary of the level-plan mock executor (hk 8211)."""

from __future__ import annotations

import ast
import json
import pathlib
import subprocess
import sys

import pytest

from app.services.level_plan_mock_executor import constants

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
PACKAGE = REPO_ROOT / "app" / "services" / "level_plan_mock_executor"
SCRIPT = REPO_ROOT / "scripts" / "level_plan_mock_executor.py"

pytestmark = pytest.mark.unit


def _load_script():
    import importlib

    return importlib.import_module("scripts.level_plan_mock_executor")


class Tripwire:
    """Fails the test if anything past the gates is touched."""

    def __init__(self, monkeypatch, script):
        self.touched: list[str] = []

        async def adapter(**kwargs):
            self.touched.append(f"adapter:{kwargs}")
            raise AssertionError("adapter built before the gates passed")

        async def plans():
            self.touched.append("plans")
            raise AssertionError("plans read before the gates passed")

        class Recorder:
            def __init__(inner):
                self.touched.append("recorder")
                raise AssertionError("journal opened before the gates passed")

        monkeypatch.setattr(script, "build_binance_spot_adapter", adapter)
        monkeypatch.setattr(script, "read_binance_plans", plans)
        monkeypatch.setattr(script, "MockStrategyRecorder", Recorder)


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [True, False])
async def test_executor_gate_off_refuses_before_db_or_network(monkeypatch, confirm):
    script = _load_script()
    monkeypatch.delenv(constants.GATE_ENV, raising=False)
    monkeypatch.setenv("BINANCE_SPOT_DEMO_ENABLED", "true")
    monkeypatch.setenv("MOCK_STRATEGY_ENABLED", "true")
    trip = Tripwire(monkeypatch, script)
    with pytest.raises(ValueError, match=constants.GATE_ENV):
        await script.run(confirm=confirm)
    assert trip.touched == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["", "false", "TRUE", "1", "yes"])
async def test_gate_is_exactly_true(monkeypatch, value):
    script = _load_script()
    monkeypatch.setenv(constants.GATE_ENV, value)
    trip = Tripwire(monkeypatch, script)
    with pytest.raises(ValueError):
        await script.run(confirm=True)
    assert trip.touched == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing", ["BINANCE_SPOT_DEMO_ENABLED", "MOCK_STRATEGY_ENABLED"]
)
async def test_existing_venue_gates_stay_anded(monkeypatch, missing):
    script = _load_script()
    monkeypatch.setenv(constants.GATE_ENV, "true")
    monkeypatch.setenv("BINANCE_SPOT_DEMO_ENABLED", "true")
    monkeypatch.setenv("MOCK_STRATEGY_ENABLED", "true")
    monkeypatch.delenv(missing)
    touched = []

    async def plans():
        touched.append("plans")

    monkeypatch.setattr(script, "read_binance_plans", plans)
    for confirm in (True, False):
        with pytest.raises(ValueError, match="=true required"):
            await script.run(confirm=confirm)
    assert touched == []


@pytest.mark.asyncio
async def test_confirm_flag_is_the_only_way_to_a_writing_run(monkeypatch):
    script = _load_script()
    monkeypatch.setenv(constants.GATE_ENV, "true")
    seen = []

    class Stop(Exception):
        pass

    async def adapter(**kwargs):
        seen.append(kwargs)
        raise Stop

    monkeypatch.setattr(script, "build_binance_spot_adapter", adapter)
    for confirm in (False, True):
        with pytest.raises(Stop):
            await script.run(confirm=confirm)
    assert seen == [
        {"confirm": False, "read_only": True},
        {"confirm": True, "read_only": False},
    ]


def test_main_reports_a_gate_refusal_as_exit_2(monkeypatch, capsys):
    script = _load_script()
    monkeypatch.delenv(constants.GATE_ENV, raising=False)
    assert script.main(["--venue", "binance_spot_demo", "--once", "--confirm"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["error"] == "ValueError" and constants.GATE_ENV in out["detail"]


def test_cli_modes_are_exclusive_and_venue_is_required(capsys):
    script = _load_script()
    with pytest.raises(SystemExit):
        script.main(["--venue", "binance_spot_demo", "--dry-run", "--confirm"])
    with pytest.raises(SystemExit):
        script.main(["--once"])
    with pytest.raises(SystemExit):
        script.main(["--venue", "ftx", "--once"])


def test_locked_limits_are_constants_and_asserted(monkeypatch):
    assert constants.LOCKED_LIMITS["max_order_notional_usdt"] == 1000
    assert constants.LOCKED_LIMITS["max_new_entries_per_run"] == 5
    constants.assert_limits_locked()
    monkeypatch.setitem(constants.LOCKED_LIMITS, "max_new_entries_per_run", 50)
    with pytest.raises(ValueError, match="locked"):
        constants.assert_limits_locked()


def test_stop_cooldown_duration_is_locked(monkeypatch):
    assert constants.LOCKED_LIMITS["stop_cooldown_hours"] == 24
    constants.assert_limits_locked()
    monkeypatch.setitem(constants.LOCKED_LIMITS, "stop_cooldown_hours", 23)
    with pytest.raises(ValueError, match="locked"):
        constants.assert_limits_locked()


# ----- import boundary --------------------------------------------------------

#: The only repository modules the executor may import. Everything is the mock
#: family (recorder, Binance spot demo, demo clients) or a read-only level-plan
#: reader; no live broker, order or approval module is on this list.
ALLOWED_MODULES = {
    "app.core.binance_demo_lifecycle",
    "app.core.config",
    "app.core.db",
    "app.models.execution_ledger",
    "app.models.review",
    # KRX tick table (a leaf module; ``app.mcp_server`` itself is side-effect-free)
    "app.mcp_server.tick_size",
    "app.services.kr_symbol_universe_service",
    "app.services.mandate.account_ref",
    "app.services.brokers.alpaca.config",
    "app.services.brokers.alpaca.endpoints",
    "app.services.brokers.alpaca.exceptions",
    "app.services.brokers.alpaca.schemas",
    "app.services.brokers.binance.demo.errors",
    "app.services.brokers.binance.demo.quantity",
    "app.services.candidate_scoring.arm_rules",
    "app.services.level_plans",
    "app.services.level_plans.readers",
    "app.services.level_plans.service",
    "app.services.market_events.session_calendar",
    "app.services.mock_strategy.crypto_brokers",
    "app.services.mock_strategy.crypto_orders",
    "app.services.mock_strategy.recorder",
    "app.services.mock_strategy.us_broker",
}
OWN_PREFIX = "app.services.level_plan_mock_executor"
GUARDED = (*sorted(PACKAGE.glob("*.py")), SCRIPT)
#: Modules under a forbidden prefix that the closure may load (leaf helpers only).
ALLOWED_IN_CLOSURE = frozenset({"app.mcp_server", "app.mcp_server.tick_size"})
#: The broker/order/mock-stack seams the mock venues touch. They may be imported
#: only inside a function, so importing the executor never loads that stack.
LAZY_MODULES = {
    # Read the Spot Demo ledger's open root for the retiring Binance runner.
    "app.services.brokers.binance.demo.ledger",
    # the KIS mock place/cancel services (hard-rule-7 attribution inside them)
    "app.mcp_server.tooling.order_execution",
    "app.mcp_server.tooling.orders_modify_cancel",
    # the mock-host KIS client (quotes and the symbol classification read)
    "app.services.brokers.kis.client",
    # the send-outcome tracker that proves "no POST created an order"
    "app.services.brokers.kis.send_outcome",
    "app.services.brokers.kis.pre_send",
}
#: The one order-send call of the package (the existing kis_mock place service).
ORDER_SEND_CALL = "_place_order_impl"


def _repository_imports(tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in {"app", "scripts", "research"}:
                    yield alias.name
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            assert not node.level, "relative import in guarded module"
            if module.split(".")[0] in {"app", "scripts", "research"}:
                yield module


def _module_level_imports(tree: ast.Module):
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in {"app", "scripts", "research"}:
                    yield alias.name
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.split(".")[0] in {"app", "scripts", "research"}:
                yield module


@pytest.mark.parametrize("path", GUARDED, ids=lambda p: p.name)
def test_broker_and_order_seams_are_imported_lazily(path):
    """The KIS mock venue may reach the broker/MCP stack only inside functions.

    A module-level import would load that stack (live order code included) for
    every user of the executor; the seams are therefore function-local and the
    closure test above proves importing the CLI loads none of them.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    module_level = set(_module_level_imports(tree))
    assert not (module_level & LAZY_MODULES), (
        f"{path.name} imports {sorted(module_level & LAZY_MODULES)} at module level"
    )
    assert not any(
        module.startswith(("app.mcp_server.", "app.services.brokers."))
        for module in module_level
        if module not in ALLOWED_MODULES
    ), f"{path.name} imports the broker/MCP stack at module level"


def test_the_only_order_send_call_is_the_kis_mock_service_with_is_mock_true():
    """The KR venue sends orders through one service call, hard-pinned to mock."""
    tree = ast.parse(
        (PACKAGE / "kis_adapter.py").read_text(encoding="utf-8"),
        filename="kis_adapter.py",
    )
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == ORDER_SEND_CALL)
            or (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == ORDER_SEND_CALL
            )
        )
    ]
    assert len(calls) == 1, "the KR venue must have exactly one order-send call"
    keywords = {keyword.arg: keyword.value for keyword in calls[0].keywords}
    assert keywords.get("is_mock") is not None
    assert isinstance(keywords["is_mock"], ast.Constant)
    assert keywords["is_mock"].value is True
    assert keywords.get("market") is not None
    assert getattr(keywords["market"], "value", None) == "kr"


@pytest.mark.parametrize("path", GUARDED, ids=lambda p: p.name)
def test_only_mock_family_modules_are_imported(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for module in _repository_imports(tree):
        assert (
            module.startswith(OWN_PREFIX)
            or module in ALLOWED_MODULES
            or module in LAZY_MODULES
        ), f"{path.name} imports unapproved dependency {module!r}"


def test_import_closure_loads_no_live_broker_or_order_module():
    forbidden = (
        "app.services.brokers.kis",
        "app.services.brokers.toss",
        "app.services.brokers.upbit",
        "app.services.brokers.kiwoom",
        "app.services.brokers.nhplug",
        "app.services.execution_intent_gateway",
        "app.services.order_proposals.dispatch",
        "app.services.order_proposals.revalidation",
        "app.services.order_execution",
        "app.mcp_server",
        "app.routers",
    )
    prefixes = json.dumps(list(forbidden))
    # The KRX tick table is a leaf helper the KR venue needs at import time; every
    # other module under a forbidden prefix still fails the closure.
    allowed = json.dumps(sorted(ALLOWED_IN_CLOSURE))
    code = (
        "import json, sys;"
        "import scripts.level_plan_mock_executor;"
        f"bad = sorted(m for m in sys.modules"
        f" if any(m == p or m.startswith(p + '.') for p in {prefixes})"
        f" and m not in {allowed});"
        "print(json.dumps(bad))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert json.loads(result.stdout.strip().splitlines()[-1]) == []
