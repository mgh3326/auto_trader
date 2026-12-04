"""hk 8457: runner output on a P2-only journal is byte-identical to origin/main.

The fixture was captured at auto_trader@0ca6d8e27, before the origin marker and
claim-side envelope were added. Regenerate only with an explicit decision.
"""

import json
from pathlib import Path

import pytest

from tests.services.brokers.kis.test_live_p2_runner import _round_trip

_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "fixtures"
    / "kis_live_p2"
    / "p2_only_round_trip_golden.json"
)


async def _render(monkeypatch, **kwargs) -> dict:
    result, state, submitted = await _round_trip(monkeypatch, **kwargs)
    return {
        "result": result,
        "submitted": [
            {k: v for k, v in item.items() if k != "before_send"} for item in submitted
        ],
        "events": [
            {
                "signal_id": event.signal_id,
                "kind": event.kind,
                "at": event.at.isoformat(),
                "payload": event.payload,
            }
            for event in state.events
        ],
    }


@pytest.mark.asyncio
async def test_p2_only_round_trips_match_the_pre_change_golden(monkeypatch):
    rendered = {
        "expensive": await _render(monkeypatch, bid="1499900", ask="1500000"),
        "cheap": await _render(monkeypatch, bid="50000", ask="50100", symbol="005930"),
    }
    text = json.dumps(rendered, sort_keys=True, indent=1, default=str) + "\n"
    assert text == _FIXTURE.read_text()
