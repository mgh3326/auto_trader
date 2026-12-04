"""The KIS mock venue through the CLI (hk 8411)."""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime

import pytest

from app.services.level_plan_mock_executor.constants import GATE_ENV, VENUE_KIS_MOCK
from tests.services.level_plan_mock_executor.helpers import FakeRecorder
from tests.services.level_plan_mock_executor.test_kis_adapter import KisVenue
from tests.services.level_plan_mock_executor.test_kis_runner import (
    NOW,
    kr_batch,
    kr_plan,
)

pytestmark = pytest.mark.unit


def _script():
    return importlib.import_module("scripts.level_plan_mock_executor")


def test_the_cli_accepts_the_kis_mock_venue():
    parsed = (
        _script()
        .build_parser()
        .parse_args(["--venue", VENUE_KIS_MOCK, "--once", "--confirm"])
    )
    assert (parsed.venue, parsed.confirm, parsed.once) == (VENUE_KIS_MOCK, True, True)


def test_the_krx_window_is_the_regular_session():
    script = _script()
    assert script._krx_is_open(datetime(2026, 12, 4, 2, 0, tzinfo=UTC)) is True
    assert script._krx_is_open(datetime(2026, 12, 3, 23, 30, tzinfo=UTC)) is False
    assert script._krx_is_open(datetime(2026, 12, 4, 7, 0, tzinfo=UTC)) is False
    assert script._venue_is_open("binance_spot_demo") is True


@pytest.mark.asyncio
async def test_a_confirm_run_uses_the_kis_mock_adapter_and_the_mock_plan_batch(
    monkeypatch,
):
    script = _script()
    venue, recorder = KisVenue(), FakeRecorder()
    batch = kr_batch(kr_plan())

    async def build(*, confirm, read_only):
        assert confirm is True
        return venue.adapter()

    async def read_plans():
        return batch

    monkeypatch.setenv(GATE_ENV, "true")
    monkeypatch.setattr(script, "build_kis_mock_adapter", build)
    monkeypatch.setattr(script, "read_kis_mock_plans", read_plans)
    monkeypatch.setattr(script, "MockStrategyRecorder", lambda: recorder)
    from app.services.level_plan_mock_executor.runner import Executor as RealExecutor

    monkeypatch.setattr(
        script, "Executor", lambda **kwargs: RealExecutor(clock=lambda: NOW, **kwargs)
    )

    report = await script.run(confirm=True, venue=VENUE_KIS_MOCK, arm="full_score")

    assert report["batch_id"] == 9
    assert [sent["side"] for sent in venue.sent][0] == "buy"
    assert recorder.rows


@pytest.mark.asyncio
async def test_the_loop_exits_when_the_gate_is_off(monkeypatch):
    script = _script()
    monkeypatch.delenv(GATE_ENV, raising=False)
    stop = script.asyncio.Event()
    code = await script.run_loop(
        confirm=False, venue=VENUE_KIS_MOCK, arm="both", interval=1, stop=stop
    )
    assert code == 0


def test_a_gate_refusal_is_exit_2_for_the_kis_mock_venue(monkeypatch, capsys):
    script = _script()
    monkeypatch.delenv(GATE_ENV, raising=False)
    assert script.main(["--venue", VENUE_KIS_MOCK, "--once", "--confirm"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "ValueError"
