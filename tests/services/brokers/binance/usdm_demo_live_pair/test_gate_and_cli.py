from __future__ import annotations

import importlib.util
import json
import pathlib
from types import ModuleType

import pytest

from app.services.brokers.binance.usdm_demo_live_pair import constants
from app.services.brokers.binance.usdm_demo_live_pair.constants import (
    GATE_ENV,
    PairLimitsChanged,
    assert_locked,
    pair_enabled,
)

ROOT = pathlib.Path(__file__).resolve().parents[5]


def load_cli() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "pair_cli", ROOT / "scripts/binance_usdm_demo_live_pair.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("value", [None, "", "1", "True", "yes", " true"])
def test_gate_is_exact_string_true_only(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(GATE_ENV, raising=False)
    else:
        monkeypatch.setenv(GATE_ENV, value)
    assert pair_enabled() is False


def test_gate_opens_only_for_exact_true(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(GATE_ENV, "true")
    assert pair_enabled() is True


def test_locked_limits_match_the_reviewed_values() -> None:
    assert_locked()


def test_locked_limits_refuse_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(constants, "ROOT_CAP", 5)
    with pytest.raises(PairLimitsChanged):
        assert_locked()


def test_cli_refuses_with_gate_off_before_any_database_or_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(GATE_ENV, raising=False)
    cli = load_cli()
    assert cli.main(["preview"]) == 2
    assert (
        "BINANCE_DEMO_LIVE_PAIR_ENABLED" in json.loads(capsys.readouterr().out)["error"]
    )


def test_cli_run_requires_confirm_even_with_gate_on(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(GATE_ENV, "true")
    monkeypatch.setenv("BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT", "b" * 64)
    cli = load_cli()
    assert cli.main(["run"]) == 2
    assert "--confirm" in json.loads(capsys.readouterr().out)["error"]


def test_cli_rejects_a_malformed_p4_fingerprint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(GATE_ENV, "true")
    monkeypatch.setenv("BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT", "not-hex")
    cli = load_cli()
    assert cli.main(["status"]) == 2
    assert "64-hex" in json.loads(capsys.readouterr().out)["error"]


def test_no_scheduler_is_registered_for_the_shadow() -> None:
    dag = (
        ROOT
        / "deploy/dagu/at-binance-usdm-demo-live-pair/at-binance-usdm-demo-live-pair.yaml"
    )
    text = dag.read_text(encoding="utf-8")
    assert "Unregistered copy only" in text
    assert "binance_usdm_demo_live_pair" in text
