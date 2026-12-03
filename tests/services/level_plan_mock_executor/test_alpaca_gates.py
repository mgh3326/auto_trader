"""Gates of the Alpaca paper venue: every refusal comes before DB or network (hk 8212)."""

from __future__ import annotations

import importlib
import json

import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.services.level_plan_mock_executor import constants
from app.services.mock_strategy.us_broker import PreDispatchRefusal

pytestmark = pytest.mark.unit


def _script():
    return importlib.import_module("scripts.level_plan_mock_executor")


class Tripwire:
    def __init__(self, monkeypatch, script):
        self.touched: list[str] = []

        async def plans():
            self.touched.append("plans")
            raise AssertionError("plans read before the gates passed")

        class Recorder:
            def __init__(inner):
                self.touched.append("recorder")
                raise AssertionError("journal opened before the gates passed")

        monkeypatch.setattr(script, "read_us_plans", plans)
        monkeypatch.setattr(script, "MockStrategyRecorder", Recorder)


@pytest.fixture
def paper_env(monkeypatch):
    monkeypatch.setenv(constants.GATE_ENV, "true")
    monkeypatch.setattr(settings, "mock_strategy_us_enabled", True)
    monkeypatch.setattr(settings, "alpaca_paper_automated_submit_enabled", True)
    monkeypatch.setattr(settings, "alpaca_paper_api_key", "k")
    monkeypatch.setattr(settings, "alpaca_paper_api_secret", SecretStr("s"))
    monkeypatch.setattr(settings, "alpaca_paper_expected_account_id_suffix", "abcd")
    monkeypatch.setattr(settings, "alpaca_paper_expected_account_number_suffix", "1234")


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [True, False])
@pytest.mark.parametrize("value", [None, "", "false", "TRUE", "1"])
async def test_executor_gate_is_exactly_true(monkeypatch, confirm, value):
    script = _script()
    if value is None:
        monkeypatch.delenv(constants.GATE_ENV, raising=False)
    else:
        monkeypatch.setenv(constants.GATE_ENV, value)
    trip = Tripwire(monkeypatch, script)
    with pytest.raises(ValueError, match=constants.GATE_ENV):
        await script.run(confirm=confirm, venue="alpaca_paper")
    assert trip.touched == []


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [True, False])
@pytest.mark.parametrize(
    "flag", ["mock_strategy_us_enabled", "alpaca_paper_automated_submit_enabled"]
)
async def test_existing_alpaca_paper_gates_stay_anded(
    monkeypatch, paper_env, confirm, flag
):
    script = _script()
    monkeypatch.setattr(settings, flag, False)
    trip = Tripwire(monkeypatch, script)
    with pytest.raises(PreDispatchRefusal, match="required"):
        await script.run(confirm=confirm, venue="alpaca_paper")
    assert trip.touched == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        "alpaca_paper_expected_account_id_suffix",
        "alpaca_paper_expected_account_number_suffix",
    ],
)
async def test_expected_account_suffixes_are_required(monkeypatch, paper_env, field):
    script = _script()
    monkeypatch.setattr(settings, field, None)
    # Missing suffixes are refused while building the paper service, before any call.
    trip = Tripwire(monkeypatch, script)
    with pytest.raises(PreDispatchRefusal, match="suffixes"):
        await script.run(confirm=True, venue="alpaca_paper")
    assert trip.touched == []


@pytest.mark.asyncio
async def test_a_bad_arm_is_refused_before_any_network(monkeypatch, paper_env):
    script = _script()
    trip = Tripwire(monkeypatch, script)
    with pytest.raises(ValueError, match="arm"):
        await script.run(confirm=False, venue="alpaca_paper", arm="Bad Arm!")
    assert trip.touched == []


@pytest.mark.asyncio
async def test_confirm_is_the_only_way_to_a_writing_run(monkeypatch, paper_env):
    script = _script()
    seen = []

    class Stop(Exception):
        pass

    async def adapter(**kwargs):
        seen.append(kwargs)
        raise Stop

    monkeypatch.setattr(script, "build_alpaca_paper_adapter", adapter)
    for confirm in (False, True):
        with pytest.raises(Stop):
            await script.run(confirm=confirm, venue="alpaca_paper")
    assert seen == [
        {"confirm": False, "read_only": True},
        {"confirm": True, "read_only": False},
    ]


@pytest.mark.asyncio
async def test_the_alpaca_venue_reads_only_the_us_market(monkeypatch, paper_env):
    script = _script()
    captured = {}

    class Adapter:
        venue = "alpaca_paper"
        account_ref = "alpaca_paper:test"

        async def aclose(self):
            return None

    async def build(**kwargs):
        return Adapter()

    class Stop(Exception):
        pass

    class FakeExecutor:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def run(self):
            raise Stop

    monkeypatch.setattr(script, "build_alpaca_paper_adapter", build)
    monkeypatch.setattr(script, "Executor", FakeExecutor)
    monkeypatch.setattr(script, "MockStrategyRecorder", lambda: object())
    with pytest.raises(Stop):
        await script.run(confirm=False, venue="alpaca_paper", arm="price_only")
    assert captured["read_plans"] is script.read_us_plans
    assert captured["arm"] == "price_only" and captured["dry_run"] is True


def test_main_reports_a_gate_refusal_as_exit_2(monkeypatch, capsys):
    script = _script()
    monkeypatch.delenv(constants.GATE_ENV, raising=False)
    args = ["--venue", "alpaca_paper", "--once", "--confirm"]
    assert script.main(args) == 2
    assert constants.GATE_ENV in json.loads(capsys.readouterr().out)["detail"]


def test_parser_takes_the_alpaca_venue_and_an_optional_arm():
    script = _script()
    parsed = script.build_parser().parse_args(
        ["--venue", "alpaca_paper", "--once", "--confirm", "--arm", "full_score"]
    )
    assert (parsed.venue, parsed.arm, parsed.confirm) == (
        "alpaca_paper",
        "full_score",
        True,
    )
    assert script.build_parser().parse_args(["--venue", "alpaca_paper"]).arm == "both"
