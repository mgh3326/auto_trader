from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.kr_signals.intraday import volume_outcome

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, ("hit", "breakout", None)),
        ({"close": Decimal(90)}, ("hit", "surge", None)),
        ({"volume": Decimal(179)}, ("no_signal", None, None)),
        ({"sessions": 19}, ("not_evaluable", None, "insufficient_history")),
        ({"time_utc": None}, ("not_evaluable", None, "missing_session_bar")),
    ],
)
def test_provisional_volume_outcomes(changes, expected):
    sample = {
        "time_utc": datetime(2026, 12, 8, 1, tzinfo=UTC),
        "sessions": 20,
        "avg_volume": Decimal(100),
        "volume": Decimal(180),
        "high": Decimal(100),
        "close": Decimal(98),
        "prior_high": Decimal(99),
    }
    assert volume_outcome(SimpleNamespace(**(sample | changes))) == expected
